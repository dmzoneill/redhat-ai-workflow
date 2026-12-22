/**
 * Command Center - Unified Tabbed Interface
 *
 * Single panel that consolidates all AI Workflow views into tabs:
 * - Overview: Agent stats, current work, environments
 * - Skills: Skill browser + real-time execution flowchart
 * - Services: Slack bot, MCP server, D-Bus explorer
 * - Memory: Memory browser, session logs, patterns
 *
 * Features:
 * - Auto-switches to Skills tab when a skill starts executing
 * - Programmatic tab switching via postMessage API
 * - Real-time updates from file watchers and D-Bus
 */

import * as vscode from "vscode";
import * as fs from "fs";
import * as path from "path";
import * as os from "os";
import { WorkflowDataProvider } from "./dataProvider";
import { getSkillsDir, getMemoryDir } from "./paths";
import { CONFIG_FILE, DBUS_SERVICES } from "./constants";
import { getStateStore, StateStore } from "./state/index";
import {
  Container,
  createContainer,
  getMessageBus,
  getNotificationService,
  MeetingService,
  SlackService,
  SessionService,
  CronService,
  SprintService,
  VideoService,
} from "./services/index";
import type {
  WorkspaceExportedState,
  SkillExecution,
  RunningSkillSummary,
  ToolModuleCC as ToolModule,
  PersonaCC as Persona,
  SkillDefinition,
  AgentStats,
} from "./data/types";
import { SprintState } from "./sprintRenderer";
import { createLogger } from "./logger";
import { getSkillExecutionWatcher } from "./skillExecutionWatcher";
// NOTE: RefreshCoordinator removed - it was sending messages that were never handled in the webview.
// UI updates now go through TabManager and tabContentUpdate messages.
import { dbus, type CronState, type MeetState } from "./dbusClient";
import type { VideoMode } from "./services/VideoService";
import { execAsync } from "./utils/index";
import {
  type ActionContext,
  handleCreateSessionAction,
  handlePerformanceAction,
  testChatLauncher,
  viewMeetingNotes,
} from "./commandCenterActions";
import {
  callMcpTool,
  checkServiceStatus,
  countToolsInModule,
  fetchOpenMRs,
  fetchSprintIssues,
  getSkillsForPersona,
  getToolCountForPersona,
  loadClaudeSessions,
  loadCursorSessions,
  loadGeminiSessions,
  loadVectorStats,
  queryDBus,
} from "./commandCenterData";
import {
  type InferenceContext,
  executeSemanticSearch,
  fetchContextStatus,
  getInferenceStats,
  refreshOllamaStatus,
  resetInferenceConfig,
  runContextTest,
  runInferenceTest,
  saveInferenceConfig,
  testOllamaInstance,
  updateInferenceConfig,
} from "./commandCenterInference";
import {
  type WorkspaceRenderContext,
  renderPersonaCards,
  renderWorkspaces,
} from "./commandCenterRenderers";
import {
  type CreateSessionMessage,
  type CurrentWorkSnapshot,
  type DBusQueryResult,
  type MeetLogEntry,
  type MeetingNoteData,
  type OllamaStatus,
  type ServiceStatus,
  type SessionSearchResult,
  type SessionStatePayload,
  type SkillsTabView,
  type SprintDBusState,
  type WorkItem,
  errorMessage,
  formatBotLog,
  formatMeetingNote,
  formatModuleName,
  formatTranscript,
  getModuleDescription,
  getModuleIcon,
  getPersonaColor,
  getPersonaIcon,
  sortPersonas,
} from "./commandCenterTypes";
import {
  MessageRouter,
  MessageContext,
  UtilityMessageHandler,
  CommandMessageHandler,
  SessionMessageHandler,
  // NOTE: SprintMessageHandler removed - SprintTab handles sprintAction directly
  // NOTE: MeetingMessageHandler removed - MeetingsTab handles meeting messages directly
  SlackMessageHandler,
  // NOTE: SkillMessageHandler removed - SkillsTab handles skill messages directly
  ServiceMessageHandler,
  // NOTE: CronMessageHandler removed - CronTab handles cron messages directly
  MeetingHistoryMessageHandler,
  VideoPreviewMessageHandler,
  MeetingAudioMessageHandler,
  InferenceMessageHandler,
  SlackPersonaTestHandler,
  // NOTE: PersonaMessageHandler removed - PersonasTab handles persona messages directly
  WorkspaceMessageHandler,
  TabMessageHandler,
  CreateSessionMessageHandler,
  PerformanceMessageHandler,
  TabManager,
  HtmlGenerator,
} from "./panels/index";

const logger = createLogger("CommandCenter");

// Debug logging - uses the main AI Workflow output channel
/** A chat entry in Cursor's composer.composerData storage. */

function debugLog(msg: string) {
  logger.log(msg);
}

// Constants imported from ./constants.ts
// Types imported from ./data/types.ts

// ============================================================================
// Command Center Panel
// ============================================================================

export class CommandCenterPanel {
  public static currentPanel: CommandCenterPanel | undefined;
  private readonly _panel: vscode.WebviewPanel;
  private readonly _extensionUri: vscode.Uri;
  private readonly _dataProvider: WorkflowDataProvider;
  private _disposables: vscode.Disposable[] = [];
  private _refreshInterval: NodeJS.Timeout | undefined;
  private _executionWatcher: fs.FSWatcher | undefined;
  private _workspaceWatcher: fs.FSWatcher | undefined;
  private _currentExecution: SkillExecution | undefined;
  private _runningSkills: RunningSkillSummary[] = []; // All running skills
  private _currentTab: string = "overview";
  private _workspaceState: WorkspaceExportedState | null = null;
  private _workspaceCount: number = 0;
  private _sessionGroupBy: "none" | "project" | "persona" = "project";
  private _sessionViewMode: "card" | "table" = "card";
  private _personaViewMode: "card" | "table" = "card";

  // Cached personas for skill lookup
  private _personasCache: Persona[] | null = null;

  // Throttle for tab re-renders to prevent flickering during rapid skill updates
  private _rerenderThrottleTimer: ReturnType<typeof setTimeout> | null = null;
  private _rerenderThrottleMs = 200; // Max ~5 re-renders/sec

  // Message router for handling webview messages
  private _messageRouter: MessageRouter;

  // Tab manager for modular tab handling
  private _tabManager: TabManager;

  // HTML generator for modular HTML generation
  private _htmlGenerator: HtmlGenerator | null = null;

  // ============================================================================
  // New Architecture: Services and State
  // ============================================================================

  // Dependency injection container
  private _container: Container | null = null;

  // Centralized state store (replaces scattered cache variables)
  private _stateStore: StateStore;

  // Domain services (extracted business logic)
  private _meetingService: MeetingService | null = null;
  private _slackService: SlackService | null = null;
  private _sessionService: SessionService | null = null;
  private _cronService: CronService | null = null;
  private _sprintService: SprintService | null = null;
  private _videoService: VideoService | null = null;

  // Service state (loaded via D-Bus from daemons)
  // TODO: Migrate these to StateStore
  private _services: Record<string, ServiceStatus> = {};
  private _ollama: Record<string, OllamaStatus> = {};
  private _cronData: Partial<CronState> = {};
  private _slackChannels: string[] = [];
  private _sprintIssues: WorkItem[] = [];
  private _sprintIssuesUpdated: string = "";
  private _meetData: Partial<MeetState> = {};
  // Cached sprint state from D-Bus (for sync access in UI updates)
  private _cachedSprintState: SprintState | null = null;

  // NOTE: _refreshCoordinator removed - UI updates now go through TabManager

  // Debounce timer for workspace watcher
  private _workspaceWatcherDebounce: NodeJS.Timeout | null = null;

  public static createOrShow(
    extensionUri: vscode.Uri,
    dataProvider: WorkflowDataProvider,
    initialTab?: string,
  ) {
    debugLog(`createOrShow() called - initialTab: ${initialTab || "none"}`);
    const column = vscode.window.activeTextEditor
      ? vscode.window.activeTextEditor.viewColumn
      : undefined;
    debugLog(
      `createOrShow() - column: ${column}, currentPanel exists: ${!!CommandCenterPanel.currentPanel}`,
    );

    if (CommandCenterPanel.currentPanel) {
      debugLog("createOrShow() - reusing existing panel, revealing...");
      CommandCenterPanel.currentPanel._panel.reveal(column);
      if (initialTab) {
        debugLog(`createOrShow() - switching to tab: ${initialTab}`);
        CommandCenterPanel.currentPanel.switchTab(initialTab);
      }
      return CommandCenterPanel.currentPanel;
    }

    debugLog("createOrShow() - creating NEW panel");
    // Allow access to screenshot directory for meeting images
    const homeDir = process.env.HOME || process.env.USERPROFILE || "";
    const screenshotDir = vscode.Uri.file(
      `${homeDir}/.config/aa-workflow/meet_bot/screenshots`,
    );
    debugLog(`createOrShow() - screenshotDir: ${screenshotDir.fsPath}`);

    const panel = vscode.window.createWebviewPanel(
      "aaCommandCenter",
      "AI Workflow Command Center",
      column || vscode.ViewColumn.One,
      {
        enableScripts: true,
        retainContextWhenHidden: true,
        localResourceRoots: [extensionUri, screenshotDir],
      },
    );
    debugLog("createOrShow() - webview panel created");

    CommandCenterPanel.currentPanel = new CommandCenterPanel(
      panel,
      extensionUri,
      dataProvider,
      initialTab,
    );
    CommandCenterPanel.currentPanel._startInitialLoad();
    debugLog("createOrShow() - CommandCenterPanel instance created");

    return CommandCenterPanel.currentPanel;
  }

  public static revive(
    panel: vscode.WebviewPanel,
    extensionUri: vscode.Uri,
    dataProvider: WorkflowDataProvider,
  ) {
    debugLog("revive() called - restoring panel from VS Code");
    CommandCenterPanel.currentPanel = new CommandCenterPanel(
      panel,
      extensionUri,
      dataProvider,
    );
    CommandCenterPanel.currentPanel._startInitialLoad();
    // Also update the module-level variable so getCommandCenterPanel() works after revive
    commandCenterPanel = CommandCenterPanel.currentPanel;
  }

  /**
   * Switch to a specific tab programmatically
   */
  private _startInitialLoad(): void {
    debugLog("Starting initial HTML render...");
    void this.update(true);
  }

  public switchTab(tabId: string) {
    this._currentTab = tabId;
    this._panel.webview.postMessage({ command: "switchTab", tab: tabId });
  }

  /**
   * Update skill execution state (called by watcher)
   * This updates the currently selected/viewed execution
   */
  public updateSkillExecution(execution: SkillExecution) {
    this._currentExecution = execution;

    // Route through TabManager so SkillsTab can update the workflow view
    debugLog(
      `updateSkillExecution: ${execution.skillName} step ${execution.currentStepIndex}/${execution.totalSteps}`,
    );
    void this._tabManager
      .handleMessage({
        command: "skillExecutionUpdate",
        execution,
      })
      .then((handled) => {
        debugLog(`updateSkillExecution: handled=${handled}`);
      });
  }

  /**
   * Update the list of all running skills (called by watcher)
   * This updates the Running Skills panel
   */
  public updateRunningSkills(runningSkills: RunningSkillSummary[]) {
    this._runningSkills = runningSkills;

    // Get stale count from watcher
    let staleCount = 0;
    try {
      const watcher = getSkillExecutionWatcher();
      if (watcher) {
        staleCount = watcher.getStaleExecutionCount();
      }
    } catch {
      // Ignore errors getting stale count
    }

    // Directly update the SkillsTab through TabManager
    // This is more reliable than postMessage since the webview message handler
    // doesn't forward runningSkillsUpdate to tabs
    debugLog(
      `updateRunningSkills: ${runningSkills.length} skills, ${staleCount} stale`,
    );
    void this._tabManager
      .handleMessage({
        command: "runningSkillsUpdate",
        runningSkills,
        staleCount,
      })
      .then((handled) => {
        debugLog(`updateRunningSkills: handled=${handled}`);
      });
  }

  private constructor(
    panel: vscode.WebviewPanel,
    extensionUri: vscode.Uri,
    dataProvider: WorkflowDataProvider,
    initialTab?: string,
  ) {
    debugLog("Constructor called - setting up panel");
    debugLog(`Constructor - initialTab: ${initialTab || "overview"}`);
    this._panel = panel;
    this._extensionUri = extensionUri;
    this._dataProvider = dataProvider;
    this._currentTab = initialTab || "overview";

    // ========================================================================
    // Initialize new architecture: Container, StateStore, and Services
    // ========================================================================
    debugLog("Constructor - initializing StateStore...");
    // Initialize centralized state store
    this._stateStore = getStateStore();
    debugLog("Constructor - StateStore initialized");

    debugLog("Constructor - creating DI Container...");
    // Initialize DI container with panel context
    this._container = createContainer({ panel, extensionUri });
    debugLog("Constructor - Container created");

    debugLog("Constructor - connecting MessageBus to webview...");
    // Connect MessageBus to webview
    const messageBus = getMessageBus();
    messageBus.connect(panel.webview);
    debugLog("Constructor - MessageBus connected");

    debugLog("Constructor - initializing services...");
    // Initialize MeetingService with dependencies
    this._meetingService = new MeetingService({
      state: this._stateStore,
      messages: messageBus,
      notifications: getNotificationService(),
    });
    debugLog("Constructor - MeetingService initialized");

    // Wire up sync callback so MeetingService can trigger refreshes
    this._meetingService.setOnSyncRequested(() => this._backgroundSync());

    // Initialize SlackService with dependencies
    this._slackService = new SlackService({
      state: this._stateStore,
      messages: messageBus,
      notifications: getNotificationService(),
    });
    debugLog("Constructor - SlackService initialized");

    // Initialize SessionService with dependencies
    this._sessionService = new SessionService({
      state: this._stateStore,
      messages: messageBus,
      notifications: getNotificationService(),
    });
    debugLog("Constructor - SessionService initialized");

    // Initialize CronService with dependencies
    this._cronService = new CronService({
      state: this._stateStore,
      messages: messageBus,
      notifications: getNotificationService(),
    });
    debugLog("Constructor - CronService initialized");

    // Initialize SprintService with dependencies
    this._sprintService = new SprintService({
      state: this._stateStore,
      messages: messageBus,
      notifications: getNotificationService(),
      queryDBus: (service, path, iface, method, args) =>
        this.queryDBus(service, path, iface, method, args),
    });
    debugLog("Constructor - SprintService initialized");

    // Wire up refresh callback for SprintService
    this._sprintService.setOnRefreshUI(() => this._loadSprintFromFile());

    // Initialize VideoService with dependencies
    this._videoService = new VideoService({
      state: this._stateStore,
      messages: messageBus,
      notifications: getNotificationService(),
      queryDBus: (service, path, iface, method, args) =>
        this.queryDBus(service, path, iface, method, args),
    });
    debugLog("Constructor - VideoService initialized");

    debugLog("Constructor - all services initialized successfully");

    // Initialize the message router with all handlers
    this._messageRouter = new MessageRouter()
      .register(new UtilityMessageHandler())
      .register(new CommandMessageHandler())
      .register(
        new SessionMessageHandler({
          // NOTE: copySessionId, searchSessions removed - SessionsTab handles them directly
          onRefresh: () => this._syncAndRefreshSessions(),
          onOpenChatSession: async (
            sessionId: string,
            sessionName?: string,
          ) => {
            await this._sessionService!.openChatSession(sessionId, sessionName);
          },
          onViewMeetingNotes: async (sessionId: string) => {
            await this._sessionService!.viewMeetingNotes(sessionId);
          },
        }),
      )
      // NOTE: SprintMessageHandler removed - SprintTab handles sprintAction directly via D-Bus
      // NOTE: MeetingMessageHandler removed - MeetingsTab handles meeting messages directly via D-Bus
      .register(
        new SlackMessageHandler({
          // NOTE: sendSlackMessage, approveSlackMessage, rejectSlackMessage, approveAllSlack removed
          // - SlackTab handles them directly via D-Bus
          onLoadHistory: async () => {
            await this._slackService!.loadHistory();
          },
          onReplyToThread: async (
            channel: string,
            text: string,
            threadTs?: string,
          ) => {
            await this._slackService!.sendMessage(
              channel,
              text,
              threadTs || "",
            );
          },
          onRefreshChannels: async () => {
            await this._slackService!.getMyChannels();
          },
          onSearchUsers: async (query: string) => {
            await this._slackService!.searchUsers(query);
          },
          onRefreshTargets: async () => {
            await this._slackService!.getMyChannels();
          },
          onSearchMessages: async (query: string) => {
            await this._slackService!.searchMessages(query);
          },
          onRefreshPending: async () => {
            await this._slackService!.getPending();
          },
          onRefreshCache: async () => {
            await this._slackService!.refreshCache();
          },
          onRefreshCacheStats: async () => {
            await this._slackService!.getCacheStats();
          },
          onLoadChannelBrowser: async (query: string) => {
            await this._slackService!.findChannel(query);
          },
          onLoadUserBrowser: async (query: string) => {
            await this._slackService!.findUser(query);
          },
          onLoadCommands: async () => {
            await this._slackService!.getCommands();
          },
          onSendCommand: async (
            commandName: string,
            args: Record<string, string>,
          ) => {
            await this._slackService!.sendCommand(commandName, args);
          },
          onLoadConfig: async () => {
            await this._slackService!.getConfig();
          },
          onSetDebugMode: async (enabled: boolean) => {
            await this._slackService!.setDebugMode(enabled);
          },
        }),
      )
      // NOTE: SkillMessageHandler removed - SkillsTab handles skill messages directly
      .register(
        new ServiceMessageHandler({
          // NOTE: refreshServices, serviceControl, testOllamaInstance removed - ServicesTab handles them directly
          onQueryDBus: (service, method, args) =>
            this.handleDBusQuery(
              service,
              method,
              args as unknown as Record<string, string>,
            ),
          onRefreshOllamaStatus: async () => {
            this._backgroundSync();
          },
        }),
      )
      // NOTE: CronMessageHandler removed - CronTab handles cron messages directly via D-Bus
      .register(
        new MeetingHistoryMessageHandler({
          // Using MeetingService for decoupled business logic
          onViewNote: (noteId: string) =>
            this._handleViewNoteWithService(Number.parseInt(noteId, 10)),
          onViewTranscript: (noteId: string) =>
            this._handleViewTranscriptWithService(Number.parseInt(noteId, 10)),
          onViewBotLog: (noteId: string) =>
            this._handleViewBotLogWithService(Number.parseInt(noteId, 10)),
          onViewLinkedIssues: (noteId: string) =>
            this._handleViewLinkedIssuesWithService(
              Number.parseInt(noteId, 10),
            ),
          onSearchNotes: async (query: string) => {
            await this._meetingService!.searchNotes(query);
          },
          onCopyTranscript: async () => {
            await this._meetingService!.copyTranscript();
          },
          onClearCaptions: async () => {
            await this._meetingService!.clearCaptions();
          },
        }),
      )
      .register(
        new VideoPreviewMessageHandler({
          // Using VideoService for decoupled business logic
          onStartVideoPreview: async (device: string, mode: string) => {
            await this._videoService!.startPreview(device, mode as VideoMode);
          },
          onStopVideoPreview: async () => {
            await this._videoService!.stopPreview();
          },
          onGetVideoPreviewFrame: async () => {
            await this._videoService!.captureAndPublishFrame();
          },
        }),
      )
      .register(
        new MeetingAudioMessageHandler({
          // Using MeetingService for decoupled business logic
          onMuteAudio: async (sessionId: string) => {
            await this._meetingService!.muteAudio(sessionId);
          },
          onUnmuteAudio: async (sessionId: string) => {
            await this._meetingService!.unmuteAudio(sessionId);
          },
          onTestTTS: async (sessionId: string) => {
            await this._meetingService!.testTTS(sessionId);
          },
          onTestAvatar: async (sessionId: string) => {
            await this._meetingService!.testAvatar(sessionId);
          },
          onPreloadJira: async (sessionId: string) => {
            await this._meetingService!.preloadJira(sessionId);
          },
          onSetDefaultMode: async (mode: string) => {
            await this._meetingService!.setDefaultMode(mode);
          },
        }),
      )
      .register(
        new InferenceMessageHandler({
          onRunInferenceTest: (
            message: string,
            persona: string,
            skill: string,
          ) => this.runInferenceTest(message, persona, skill),
          onGetInferenceStats: () => this.getInferenceStats(),
          onUpdateInferenceConfig: (key: string, value: unknown) =>
            this.updateInferenceConfig(key, value),
          onSemanticSearch: (query: string, project: string) =>
            this.executeSemanticSearch(query, project),
          onResetInferenceConfig: () => this.resetInferenceConfig(),
          onSaveInferenceConfig: () => this.saveInferenceConfig(),
        }),
      )
      .register(
        new SlackPersonaTestHandler({
          onRunPersonaTest: (query: string) => this.runContextTest(query),
          onFetchContextStatus: () => this.fetchContextStatus(),
        }),
      )
      // NOTE: PersonaMessageHandler removed - PersonasTab handles persona messages directly
      .register(
        new WorkspaceMessageHandler({
          // NOTE: changeSessionGroupBy, changeSessionViewMode, refreshSessionsNow removed - SessionsTab handles them directly
          onViewWorkspaceTools: (uri: string) => this._viewWorkspaceTools(uri),
          onSwitchToWorkspace: (uri: string) => this._switchToWorkspace(uri),
          onChangeWorkspacePersona: (uri: string, persona: string) =>
            this._changeWorkspacePersona(uri, persona),
          onRemoveWorkspace: (uri: string) => this._removeWorkspace(uri),
        }),
      )
      .register(
        new TabMessageHandler({
          onSwitchTab: (tab: string) => {
            this._currentTab = tab;
            // Also update the TabManager's active tab so getActiveTab() returns the correct tab
            void this._tabManager.switchTab(tab);
            logger.log(`Switched to tab: ${tab}`);
            if (tab === "sprint") {
              logger.log("Sprint tab selected - loading from file (no sync)");
              this._loadSprintFromFile();
            }
            // Re-render the tab content to show latest data
            // This is needed because tab data may have changed while viewing another tab
            this._triggerTabRerender();
          },
          onOpenConfigFile: () => this.openConfigFile(),
          onRefreshIssues: () => this._backgroundSync(),
        }),
      )
      .register(
        new CreateSessionMessageHandler({
          onCreateSessionAction: (
            action: string,
            message: CreateSessionMessage,
          ) => this.handleCreateSessionAction(action, message),
        }),
      )
      .register(
        new PerformanceMessageHandler({
          onPerformanceAction: (
            action: string,
            questionId?: string,
            category?: string,
            description?: string,
          ) =>
            this.handlePerformanceAction(
              action,
              questionId,
              category,
              description,
            ),
        }),
      );

    debugLog("Constructor - initializing TabManager...");
    // Initialize the tab manager
    this._tabManager = new TabManager();
    this._tabManager.setContext({
      extensionUri: this._extensionUri,
      webview: this._panel.webview,
    });
    // Inject services into tabs so they can use Services instead of D-Bus directly
    this._tabManager.setServices({
      meeting: this._meetingService,
      slack: this._slackService,
      session: this._sessionService,
      cron: this._cronService,
      sprint: this._sprintService,
      video: this._videoService,
    });
    // Set up render callback so tabs can trigger re-renders when their state changes
    this._tabManager.setRenderCallback(() => {
      // Skip re-render if Skills tab is showing the mind map (D3 simulation would restart)
      const skillsTab = this._tabManager.getTab("skills") as
        SkillsTabView | undefined;
      const skipRerender =
        this._currentTab === "skills" && skillsTab?.isMindMapActive?.();

      if (skipRerender) {
        debugLog("Tab requested re-render - SKIPPED (mind map active)");
        return;
      }

      debugLog("Tab requested re-render");
      this._triggerTabRerender();
    });
    debugLog("Constructor - TabManager initialized");

    debugLog("Constructor - initializing HtmlGenerator...");
    // Initialize the HTML generator
    this._htmlGenerator = new HtmlGenerator(this._tabManager, {
      extensionUri: this._extensionUri,
      webview: this._panel.webview,
      currentTab: this._currentTab,
    });
    debugLog("Constructor - HtmlGenerator initialized");

    // NOTE: RefreshCoordinator removed - UI updates go through TabManager

    // CRITICAL: Set up message handler FIRST, before any HTML is set
    // This ensures we don't miss any messages from the webview
    debugLog("Constructor - setting up onDidReceiveMessage handler FIRST");
    this._panel.webview.onDidReceiveMessage(
      async (message) => {
        // Support both 'command' and 'type' message formats
        const msgType = message.command || message.type;
        debugLog(`Received message: ${msgType} - ${JSON.stringify(message)}`);

        // Bridge webview console logs to Output panel
        if (msgType === "webviewLog") {
          const level = message.level || "log";
          debugLog(`[Webview ${level}] ${message.message}`);
          return;
        }

        // First, try to handle via TabManager (for tab-specific messages)
        const handledByTab = await this._tabManager.handleMessage(message);
        if (handledByTab) {
          debugLog(`Message handled by TabManager: ${msgType}`);
          return;
        }

        // Second, try to handle via MessageRouter
        const routerContext: MessageContext = {
          panel: this._panel,
          extensionUri: this._extensionUri,
          postMessage: (msg) => this._panel.webview.postMessage(msg),
        };
        const handledByRouter = await this._messageRouter.route(
          message,
          routerContext,
        );
        if (handledByRouter) {
          debugLog(`Message handled by MessageRouter: ${msgType}`);
          return;
        }

        // All messages should be handled by TabManager or MessageRouter
        // Log any unhandled messages for debugging
        debugLog(`Unhandled message type: ${msgType}`);
      },
      null,
      this._disposables,
    );

    // Now set up the rest of the panel after message handler is ready
    debugLog("Constructor - setting up onDidDispose handler");
    this._panel.onDidDispose(() => this.dispose(), null, this._disposables);

    // Handle panel visibility changes (e.g., after system wake or tab switch)
    debugLog("Constructor - setting up onDidChangeViewState handler");
    this._panel.onDidChangeViewState(
      (e) => {
        if (e.webviewPanel.visible) {
          debugLog("Panel became visible - refreshing data");
          // Background sync will refresh tab data
          this._backgroundSync();
        }
      },
      null,
      this._disposables,
    );

    // Load workspace state before first render
    debugLog("Constructor - loading workspace state...");
    this._loadWorkspaceState();
    debugLog("Constructor - workspace state loaded");

    // Initial HTML render is kicked off by _startInitialLoad() right after construction (S7059)

    debugLog("Constructor - starting execution watcher...");
    this.startExecutionWatcher();
    debugLog("Constructor - execution watcher started");

    debugLog("Constructor - setting up workspace watcher...");
    this._setupWorkspaceWatcher();
    debugLog("Constructor - workspace watcher setup complete");

    // Initial data dispatch after first load (environments and inference stats are separate)
    setTimeout(() => {
      this._dispatchAllUIUpdates();
      void this.checkEnvironmentHealth();
      void this.getInferenceStats();
      // Also refresh service status via D-Bus on initial load
      this._refreshServicesViaDBus().catch((e) => {
        debugLog(`Failed to refresh services via D-Bus on init: ${e}`);
      });
      // Load Slack discovery data via SlackService
      if (this._slackService) {
        this._slackService.getCacheStats().catch((e) => {
          debugLog(`Failed to load Slack cache stats on init: ${e}`);
        });
        this._slackService.findChannel("").catch((e) => {
          debugLog(`Failed to load Slack channel browser on init: ${e}`);
        });
        this._slackService.findUser("").catch((e) => {
          debugLog(`Failed to load Slack user browser on init: ${e}`);
        });
        this._slackService.getPending().catch((e) => {
          debugLog(`Failed to load Slack pending on init: ${e}`);
        });
        this._slackService.getConfig().catch((e) => {
          debugLog(`Failed to load Slack config on init: ${e}`);
        });
        this._slackService.getMyChannels().catch((e) => {
          debugLog(`Failed to load Slack targets on init: ${e}`);
        });
      }
      // Load sprint issues for the Overview page
      this._loadSprintFromFile();
    }, 500);

    // Tiered auto-refresh using epoch time modulo for different data types:
    // - Every 1 second: Session state (active session detection - critical for UI)
    // - Every 5 seconds: Meetings (current meeting status, countdown timers)
    // - Every 10 seconds: Everything else (services, ollama, MCP, inference stats)
    // This provides responsive session updates while avoiding excessive polling for slower-changing data
    this._refreshInterval = setInterval(() => {
      this._tieredBackgroundSync();
    }, 1000);

    debugLog("Constructor complete - panel ready");
  }

  private _getInferenceContext(): InferenceContext {
    return {
      extensionUri: this._extensionUri,
      ollama: this._ollama,
      webview: this._panel.webview,
      tabManager: this._tabManager,
      getCachedPersonas: () => this.getCachedPersonas(),
    };
  }

  private async refreshOllamaStatus(): Promise<void> {
    return refreshOllamaStatus(this._getInferenceContext());
  }

  private async testOllamaInstance(instance: string): Promise<void> {
    return testOllamaInstance(this._getInferenceContext(), instance);
  }

  private async runInferenceTest(
    message: string,
    persona: string,
    skill: string,
  ): Promise<void> {
    return runInferenceTest(
      this._getInferenceContext(),
      message,
      persona,
      skill,
    );
  }

  private async runContextTest(query: string): Promise<void> {
    return runContextTest(this._getInferenceContext(), query);
  }

  private async fetchContextStatus(): Promise<void> {
    return fetchContextStatus(this._getInferenceContext());
  }

  private async getInferenceStats(): Promise<void> {
    return getInferenceStats(this._getInferenceContext());
  }

  private async updateInferenceConfig(
    key: string,
    value: unknown,
  ): Promise<void> {
    return updateInferenceConfig(key, value);
  }

  private async resetInferenceConfig(): Promise<void> {
    return resetInferenceConfig();
  }

  private async saveInferenceConfig(): Promise<void> {
    return saveInferenceConfig();
  }

  private async executeSemanticSearch(
    query: string,
    project: string,
  ): Promise<void> {
    return executeSemanticSearch(this._getInferenceContext(), query, project);
  }
  private startExecutionWatcher() {
    // File watching removed - skill execution state comes from D-Bus via stats daemon
    // The 10-second auto-refresh interval handles updates via D-Bus polling
    debugLog(
      "Skill execution state loaded via D-Bus - no file watching needed",
    );

    // Load initial state via D-Bus
    this.loadExecutionStateAsync().catch((e) => {
      debugLog(`Initial skill execution load failed: ${e}`);
    });

    // Also request current running skills from the watcher on startup
    // This ensures the Running Skills panel is populated when the Command Center opens
    this._loadRunningSkillsFromWatcher();
  }

  /**
   * Load running skills from the SkillExecutionWatcher and update the UI.
   * This is called on startup to populate the Running Skills panel.
   */
  private _loadRunningSkillsFromWatcher() {
    try {
      const watcher = getSkillExecutionWatcher();
      if (watcher) {
        const runningExecutions = watcher.getRunningExecutions();
        const staleCount = watcher.getStaleExecutionCount();
        debugLog(
          `Loading ${runningExecutions.length} running skills from watcher (${staleCount} stale)`,
        );
        this.updateRunningSkills(runningExecutions);
      }
    } catch (e) {
      debugLog(`Failed to load running skills from watcher: ${e}`);
    }
  }

  /**
   * Trigger async execution state load (synchronous wrapper).
   * Call loadExecutionStateAsync() directly for async access.
   */
  private triggerExecutionStateLoad() {
    // Trigger async load - results will update UI when ready
    this.loadExecutionStateAsync().catch(() => {
      // Silently ignore errors - D-Bus may not be available
    });
  }

  /**
   * Load skill execution state via D-Bus from Stats daemon.
   */
  private async loadExecutionStateAsync(): Promise<void> {
    try {
      const result = await dbus.stats_getSkillExecution();
      if (result.success && result.data) {
        // The stats daemon sends the camelCase SkillExecution shape from data/types,
        // not the snake_case interface declared on the D-Bus client.
        const payload = result.data as unknown as {
          execution?: SkillExecution;
        } & SkillExecution;
        this.updateSkillExecution(payload.execution || payload);
      }
    } catch {
      // D-Bus may not be available
    }
  }

  public dispose() {
    CommandCenterPanel.currentPanel = undefined;

    if (this._refreshInterval) {
      clearInterval(this._refreshInterval);
    }

    if (this._executionWatcher) {
      this._executionWatcher.close();
    }

    if (this._workspaceWatcher) {
      this._workspaceWatcher.close();
    }

    if (this._workspaceWatcherDebounce) {
      clearTimeout(this._workspaceWatcherDebounce);
    }

    // NOTE: RefreshCoordinator disposal removed - it was dead code

    this._panel.dispose();

    while (this._disposables.length) {
      const x = this._disposables.pop();
      if (x) {
        x.dispose();
      }
    }
  }

  // ============================================================================
  // Data Loading
  // ============================================================================

  /**
   * Returns cached agent stats (synchronous access).
   * Call loadStatsAsync() to refresh the cache.
   */
  private getCachedStats(): AgentStats | null {
    return this._cachedAgentStats;
  }

  private _cachedAgentStats: AgentStats | null = null;

  /**
   * Load agent stats via StatsDaemon D-Bus.
   * Falls back to file read if D-Bus unavailable.
   */
  private async loadStatsAsync(): Promise<AgentStats | null> {
    try {
      const result = await dbus.stats_getAgentStats();
      if (result.success && result.data?.stats) {
        this._cachedAgentStats = result.data.stats;
        return this._cachedAgentStats;
      }
    } catch (e) {
      debugLog(`Failed to load stats via D-Bus: ${e}`);
    }
    return this._cachedAgentStats;
  }

  /**
   * Returns cached current work (synchronous access).
   * Call loadCurrentWorkAsync() to refresh the cache.
   */
  private getCachedCurrentWork(): CurrentWorkSnapshot {
    return (
      this._cachedCurrentWork || {
        activeIssue: null,
        activeMR: null,
        followUps: [],
        sprintIssues: [],
        activeRepo: null,
        totalActiveIssues: 0,
        totalActiveMRs: 0,
        allActiveIssues: [],
        allActiveMRs: [],
      }
    );
  }

  /**
   * Fetch open MRs from GitLab via MCP tool
   */
  private async fetchOpenMRs(): Promise<WorkItem[]> {
    return fetchOpenMRs();
  }

  private async fetchSprintIssues(): Promise<WorkItem[]> {
    return fetchSprintIssues();
  }
  private async refreshSprintIssues(): Promise<void> {
    logger.log("refreshSprintIssues() called - loading from cache");
    this._loadSprintFromFile();
  }

  /**
   * Load sprint data via D-Bus and update UI.
   *
   * ARCHITECTURE: Sprint state is loaded via D-Bus from the sprint daemon.
   */
  private _loadSprintFromFile(): void {
    logger.log("_loadSprintFromFile() called - loading via D-Bus");
    // Trigger async D-Bus load
    this._loadSprintViaDBusAndUpdateUI().catch((e) => {
      console.error("Failed to load sprint via D-Bus:", e);
    });
  }

  /**
   * Load sprint state via D-Bus and update UI (async implementation).
   */
  private async _loadSprintViaDBusAndUpdateUI(): Promise<void> {
    try {
      const sprintData = await this._loadSprintStateViaDBus();

      if (!sprintData) {
        logger.log("No sprint data from D-Bus");
        return;
      }

      const issues = sprintData.issues || [];
      logger.log(`Loaded ${issues.length} sprint issues via D-Bus`);

      // Build SprintState from D-Bus data
      const sprintState: SprintState = {
        currentSprint: sprintData.currentSprint || null,
        nextSprint: sprintData.nextSprint || null,
        issues: issues,
        automaticMode: sprintData.automaticMode ?? false,
        manuallyStarted: sprintData.manuallyStarted ?? false,
        backgroundTasks: sprintData.backgroundTasks ?? false,
        lastUpdated: sprintData.lastUpdated || new Date().toISOString(),
        processingIssue: sprintData.processingIssue || null,
      };

      // Cache for synchronous access in UI updates
      this._cachedSprintState = sprintState;

      // NOTE: Dead postMessage calls removed (sprintIssuesUpdate, sprintTabUpdate)
      // These messages were never handled in the webview.
      // The SprintTab class handles its own rendering via TabManager.
    } catch (e) {
      console.error("Failed to load sprint via D-Bus:", e);
    }
  }

  /**
   * Check environment health by testing kubectl connectivity
   */
  private async checkEnvironmentHealth(): Promise<void> {
    const envFile = path.join(getMemoryDir(), "state", "environments.yaml");

    // Check stage
    try {
      const { stdout: stageOut } = await execAsync(
        `kubectl --kubeconfig=/home/daoneill/.kube/config.s get pods -n tower-analytics-stage --no-headers 2>&1 | head -1`,
        { timeout: 10000 },
      );
      const stageHealthy = stageOut.includes("Running");

      // Check prod
      const { stdout: prodOut } = await execAsync(
        `kubectl --kubeconfig=/home/daoneill/.kube/config.p get pods -n tower-analytics-prod --no-headers 2>&1 | head -1`,
        { timeout: 10000 },
      );
      const prodHealthy = prodOut.includes("Running");

      // Update environments.yaml
      if (fs.existsSync(envFile)) {
        let content = fs.readFileSync(envFile, "utf-8");
        const now = new Date().toISOString();

        // Update stage status
        content = content.replace(
          /(stage:[\s\S]*?status:\s*)\w+/,
          `$1${stageHealthy ? "healthy" : "degraded"}`,
        );
        content = content.replace(
          /(stage:[\s\S]*?last_check:\s*)'[^']*'/,
          `$1'${now}'`,
        );

        // Update prod status
        content = content.replace(
          /(production:[\s\S]*?status:\s*)\w+/,
          `$1${prodHealthy ? "healthy" : "degraded"}`,
        );
        content = content.replace(
          /(production:[\s\S]*?last_check:\s*)'[^']*'/,
          `$1'${now}'`,
        );

        fs.writeFileSync(envFile, content);
      }

      // Update UI
      this._panel.webview.postMessage({
        type: "environmentUpdate",
        stage: stageHealthy ? "healthy" : "degraded",
        prod: prodHealthy ? "healthy" : "degraded",
      });
    } catch (e) {
      console.error("Failed to check environment health:", e);
    }
  }

  // Cache for skills loaded via D-Bus
  private _skillsCache: SkillDefinition[] | null = null;

  /**
   * Load skills list via D-Bus from ConfigDaemon.
   * Falls back to file-based loading if D-Bus fails.
   */
  private async loadSkillsListAsync(): Promise<SkillDefinition[]> {
    try {
      const result = await dbus.config_getSkillsList();
      if (result.success && result.data) {
        const data = result.data;
        const skills = (data.skills || []).map((s) => ({
          name: s.name,
          description: s.description || "",
          category: "general",
        }));
        this._skillsCache = skills;
        return skills;
      }
    } catch (e) {
      console.error("Failed to load skills via D-Bus:", e);
    }
    return this._skillsCache || [];
  }

  /**
   * Returns cached skills list (synchronous access).
   * Call loadSkillsListAsync() to refresh the cache.
   */
  private getCachedSkillsList(): SkillDefinition[] {
    return this._skillsCache || [];
  }

  private async loadSkillDefinition(skillName: string) {
    try {
      const result = await dbus.config_getSkillDefinition(skillName);
      if (result.success && result.data) {
        const data = result.data;
        const skill = data.skill;
        if (skill && skill._raw_yaml) {
          this._panel.webview.postMessage({
            command: "skillDefinition",
            skillName,
            content: skill._raw_yaml,
          });
          return;
        }
      }
    } catch (e) {
      console.error("Failed to load skill definition via D-Bus:", e);
    }
    // Send empty content if D-Bus failed
    this._panel.webview.postMessage({
      command: "skillDefinition",
      skillName,
      content: `# Skill ${skillName} not available`,
    });
  }

  /**
   * Select a running skill to view its execution details
   */
  private _selectRunningSkill(executionId: string) {
    // Import the watcher to select the execution
    const watcher = getSkillExecutionWatcher();
    if (watcher) {
      watcher.selectExecution(executionId);
    }
  }

  /**
   * Clear all stale/dead skill executions
   */
  private async _clearStaleSkills() {
    const watcher = getSkillExecutionWatcher();
    if (watcher) {
      const cleared = await watcher.clearStaleExecutions();
      if (cleared > 0) {
        vscode.window.showInformationMessage(
          `Cleared ${cleared} stale skill execution(s)`,
        );
      } else {
        vscode.window.showInformationMessage(
          "No stale skill executions to clear",
        );
      }
    }
  }

  /**
   * Clear a specific skill execution
   */
  private async _clearSkillExecution(executionId: string) {
    const watcher = getSkillExecutionWatcher();
    if (watcher) {
      const success = await watcher.clearExecution(executionId);
      if (success) {
        vscode.window.showInformationMessage("Skill execution cleared");
      } else {
        vscode.window.showWarningMessage("Failed to clear skill execution");
      }
    }
  }

  private async openSkillFile(skillName: string) {
    try {
      const skillsDir = getSkillsDir();
      const filePath = path.join(skillsDir, `${skillName}.yaml`);

      if (fs.existsSync(filePath)) {
        const doc = await vscode.workspace.openTextDocument(filePath);
        await vscode.window.showTextDocument(doc);
      }
    } catch (e) {
      vscode.window.showErrorMessage(`Failed to open skill file: ${e}`);
    }
  }

  /**
   * Returns cached memory health (synchronous access).
   * Call getMemoryHealthAsync() to refresh the cache.
   */
  private getCachedMemoryHealth(): {
    totalSize: string;
    sessionLogs: number;
    lastSession: string;
    patterns: number;
  } {
    return (
      this._cachedMemoryHealth || {
        totalSize: "Unknown",
        sessionLogs: 0,
        lastSession: "Unknown",
        patterns: 0,
      }
    );
  }

  /**
   * Returns cached memory files (synchronous access).
   * Call loadMemoryFilesAsync() to refresh the cache.
   */
  private getCachedMemoryFiles(): {
    state: string[];
    learned: string[];
    sessions: string[];
    knowledge: { project: string; persona: string; confidence: number }[];
  } {
    return (
      this._cachedMemoryFiles || {
        state: [],
        learned: [],
        sessions: [],
        knowledge: [],
      }
    );
  }

  // Cache for memory health
  private _cachedMemoryHealth: {
    totalSize: string;
    sessionLogs: number;
    lastSession: string;
    patterns: number;
  } | null = null;

  /**
   * Load memory health via MemoryDaemon D-Bus.
   */
  private async getMemoryHealthAsync(): Promise<{
    totalSize: string;
    sessionLogs: number;
    lastSession: string;
    patterns: number;
  }> {
    try {
      const result = await dbus.memory_getHealth();
      if (result.success && result.data?.health) {
        const health = result.data.health;
        this._cachedMemoryHealth = {
          totalSize: health.totalSize || "Unknown",
          sessionLogs: health.sessionLogs || 0,
          lastSession: health.lastSession || "Unknown",
          patterns: health.patterns || 0,
        };
        return this._cachedMemoryHealth;
      }
    } catch (e) {
      console.error("Failed to load memory health via D-Bus:", e);
    }
    return (
      this._cachedMemoryHealth || {
        totalSize: "Unknown",
        sessionLogs: 0,
        lastSession: "Unknown",
        patterns: 0,
      }
    );
  }

  // Cache for memory files
  private _cachedMemoryFiles: {
    state: string[];
    learned: string[];
    sessions: string[];
    knowledge: { project: string; persona: string; confidence: number }[];
  } | null = null;

  /**
   * Load memory files via MemoryDaemon D-Bus.
   */
  private async loadMemoryFilesAsync(): Promise<{
    state: string[];
    learned: string[];
    sessions: string[];
    knowledge: { project: string; persona: string; confidence: number }[];
  }> {
    try {
      const result = await dbus.memory_getFiles();
      if (result.success && result.data?.files) {
        const files = result.data.files;
        this._cachedMemoryFiles = {
          state: files.state || [],
          learned: files.learned || [],
          sessions: files.sessions || [],
          knowledge: (files.knowledge || []).map(
            (k: { persona?: string; file?: string; confidence?: number }) => ({
              project: k.persona || "",
              persona: k.file || "",
              confidence: k.confidence || 0,
            }),
          ),
        };
        return this._cachedMemoryFiles;
      }
    } catch (e) {
      console.error("Failed to load memory files via D-Bus:", e);
    }
    return (
      this._cachedMemoryFiles || {
        state: [],
        learned: [],
        sessions: [],
        knowledge: [],
      }
    );
  }

  // Cache for current work
  private _cachedCurrentWork: CurrentWorkSnapshot | null = null;

  /**
   * Load current work via MemoryDaemon D-Bus.
   */
  private async loadCurrentWorkAsync(): Promise<CurrentWorkSnapshot> {
    try {
      const result = await dbus.memory_getCurrentWork();
      if (result.success && result.data?.work) {
        const work = result.data.work;
        // Map D-Bus response to expected format
        const activeIssue = work.activeIssue || work.activeIssues?.[0] || null;
        const activeMR = work.activeMR || work.openMRs?.[0] || null;
        const activeRepo = activeIssue?.repo || null;

        this._cachedCurrentWork = {
          activeIssue,
          activeMR,
          followUps: work.followUps || [],
          sprintIssues: [],
          activeRepo,
          totalActiveIssues: work.activeIssues?.length || (activeIssue ? 1 : 0),
          totalActiveMRs: work.openMRs?.length || (activeMR ? 1 : 0),
          allActiveIssues: (work.activeIssues || []).map((i) => ({
            key: i.key || "",
            summary: i.summary || "",
            project: i.repo || "automation-analytics-backend",
            workspace: "current",
          })),
          allActiveMRs: (work.openMRs || []).map((m) => ({
            id: String(m.id || ""),
            title: m.title || "",
            project: "automation-analytics-backend",
            workspace: "current",
          })),
        };
        return this._cachedCurrentWork;
      }
    } catch (e) {
      console.error("Failed to load current work via D-Bus:", e);
    }
    return (
      this._cachedCurrentWork || {
        activeIssue: null,
        activeMR: null,
        followUps: [],
        sprintIssues: [],
        activeRepo: null,
        totalActiveIssues: 0,
        totalActiveMRs: 0,
        allActiveIssues: [],
        allActiveMRs: [],
      }
    );
  }

  private loadVectorStats() {
    return loadVectorStats();
  }
  private async handleDBusQuery(
    serviceName: string,
    methodName: string,
    methodArgs?: Record<string, string>,
  ) {
    const service = DBUS_SERVICES.find((s) => s.name === serviceName);
    if (!service) {
      this._panel.webview.postMessage({
        type: "dbusResult",
        success: false,
        error: "Service not found",
      });
      return;
    }

    const methodDef = service.methods.find((m) => m.name === methodName);

    // Build D-Bus arguments from method definition
    let dbusArgs: { type: string; value: string }[] | undefined;
    if (methodDef?.args && methodDef.args.length > 0) {
      dbusArgs = methodDef.args.map((arg) => ({
        type: arg.type === "int32" ? "int32" : "string",
        value: methodArgs?.[arg.name] ?? arg.default ?? "",
      }));
    }

    const result = await this.queryDBus(
      service.service,
      service.path,
      service.interface,
      methodName,
      dbusArgs,
    );

    this._panel.webview.postMessage({
      type: "dbusResult",
      service: serviceName,
      method: methodName,
      ...result,
    });
  }

  private async queryDBus(
    service: string,
    objectPath: string,
    iface: string,
    method: string,
    args?: { type: string; value: string }[],
  ): Promise<DBusQueryResult> {
    return queryDBus(service, objectPath, iface, method, args);
  }
  private async refreshServiceStatus() {
    const serviceStatuses: ({ name: string } & ServiceStatus)[] = [];

    for (const service of DBUS_SERVICES) {
      const status = await this.checkServiceStatus(service);
      serviceStatuses.push({
        name: service.name,
        ...status,
      });
    }

    const mcpStatus = await this.checkMCPServerStatus();

    this._panel.webview.postMessage({
      type: "serviceStatus",
      services: serviceStatuses,
      mcp: mcpStatus,
    });
  }

  private async checkServiceStatus(
    service: (typeof DBUS_SERVICES)[0],
  ): Promise<ServiceStatus> {
    return checkServiceStatus(service);
  }
  private async checkMCPServerStatus(): Promise<{
    running: boolean;
    pid?: number;
  }> {
    try {
      // Check for MCP server running - could be via mcp_proxy.py or directly via "python -m server"
      const { stdout } = await execAsync(
        "pgrep -f 'mcp_proxy.py|python.*-m server'",
      );
      const pids = stdout.trim().split("\n").filter(Boolean);
      if (pids.length > 0) {
        const pid = Number.parseInt(pids[0], 10);
        const status = { running: !Number.isNaN(pid), pid };
        // Update internal cache for tab badge calculation
        this._services.mcp = status;
        return status;
      }
      this._services.mcp = { running: false };
      return { running: false };
    } catch {
      this._services.mcp = { running: false };
      return { running: false };
    }
  }

  private async handleServiceControl(action: string, service: string) {
    // Map service names to systemd units
    const serviceUnits: Record<string, string> = {
      slack: "bot-slack.service",
      cron: "bot-cron.service",
      meet: "bot-meet.service",
      sprint: "bot-sprint.service",
      video: "bot-video.service",
      session: "bot-session.service",
      config: "bot-config.service",
      memory: "bot-memory.service",
      stats: "bot-stats.service",
      slop: "bot-slop.service",
    };

    const unit = serviceUnits[service];
    if (!unit) {
      vscode.window.showErrorMessage(`Unknown service: ${service}`);
      return;
    }

    try {
      switch (action) {
        case "start":
          await execAsync(`systemctl --user start ${unit}`);
          vscode.window.showInformationMessage(`Started ${service} service`);
          // Refresh status after a short delay
          setTimeout(() => {
            this._loadWorkspaceState();
            this._dispatchAllUIUpdates();
          }, 1000);
          break;

        case "stop": {
          // Try D-Bus shutdown first for graceful stop
          const dbusService = DBUS_SERVICES.find((s) =>
            s.name.toLowerCase().includes(service),
          );
          if (dbusService) {
            try {
              await this.queryDBus(
                dbusService.service,
                dbusService.path,
                dbusService.interface,
                "Shutdown",
              );
              vscode.window.showInformationMessage(
                `Stopping ${service} service...`,
              );
            } catch {
              // Fall back to systemctl
              await execAsync(`systemctl --user stop ${unit}`);
              vscode.window.showInformationMessage(
                `Stopped ${service} service`,
              );
            }
          } else {
            await execAsync(`systemctl --user stop ${unit}`);
            vscode.window.showInformationMessage(`Stopped ${service} service`);
          }
          // Refresh after a short delay
          setTimeout(() => {
            this._loadWorkspaceState();
            this._dispatchAllUIUpdates();
          }, 1000);
          break;
        }

        case "logs": {
          // Always use journalctl -f in a terminal for live log streaming
          const terminal = vscode.window.createTerminal(`${service} logs`);
          terminal.show();
          terminal.sendText(`journalctl --user -u ${unit} -f`);
          break;
        }
      }
    } catch (e) {
      vscode.window.showErrorMessage(
        `Service control failed: ${errorMessage(e)}`,
      );
    }
  }

  // ============================================================================
  // Create Session Tab Methods
  // ============================================================================

  /**
   * Call an MCP tool via HTTP to the workflow server
   */
  private _getActionContext(): ActionContext {
    return {
      panel: this._panel,
      workspaceState: this._workspaceState,
      dispatchAllUIUpdates: () => this._dispatchAllUIUpdates(),
      callMcpTool: (toolName, args) => callMcpTool(toolName, args),
      loadCursorSessions: () => loadCursorSessions(),
      loadClaudeSessions: () => loadClaudeSessions(),
      loadGeminiSessions: () => loadGeminiSessions(),
    };
  }

  private async handleCreateSessionAction(
    action: string,
    message: CreateSessionMessage,
  ): Promise<void> {
    return handleCreateSessionAction(this._getActionContext(), action, message);
  }

  private async handlePerformanceAction(
    action: string,
    questionId?: string,
    category?: string,
    description?: string,
  ): Promise<void> {
    return handlePerformanceAction(action, questionId, category, description);
  }

  private async testChatLauncher(
    issueKey?: string,
    returnToCurrentChat: boolean = false,
  ): Promise<void> {
    return testChatLauncher(issueKey, returnToCurrentChat);
  }
  private async _handleViewNoteWithService(noteId: number): Promise<void> {
    const note = await this._meetingService!.getMeetingNote(noteId);
    if (note) {
      const content = this._meetingService!.formatMeetingNote(note);
      const doc = await vscode.workspace.openTextDocument({
        content,
        language: "markdown",
      });
      await vscode.window.showTextDocument(doc, { preview: false });
    } else {
      void getNotificationService().warning(`Meeting note ${noteId} not found`);
    }
  }

  private async _handleViewTranscriptWithService(
    noteId: number,
  ): Promise<void> {
    const transcript = await this._meetingService!.getTranscript(noteId);
    if (transcript) {
      const content = this._meetingService!.formatTranscript(transcript);
      const doc = await vscode.workspace.openTextDocument({
        content,
        language: "markdown",
      });
      await vscode.window.showTextDocument(doc, { preview: false });
    } else {
      void getNotificationService().warning(
        `Transcript for meeting ${noteId} not found`,
      );
    }
  }

  private async _handleViewBotLogWithService(noteId: number): Promise<void> {
    const log = await this._meetingService!.getBotLog(noteId);
    if (log) {
      const content = this._meetingService!.formatBotLog(log);
      const doc = await vscode.workspace.openTextDocument({
        content,
        language: "log",
      });
      await vscode.window.showTextDocument(doc, { preview: false });
    } else {
      void getNotificationService().warning(
        `Bot log for meeting ${noteId} not found`,
      );
    }
  }

  private async _handleViewLinkedIssuesWithService(
    noteId: number,
  ): Promise<void> {
    const issues = await this._meetingService!.getLinkedIssues(noteId);
    if (issues && issues.length > 0) {
      const items = issues.map((issue) => ({
        label: issue.key || issue.id || "Unknown",
        description: issue.summary || issue.title,
        url:
          issue.url ||
          `https://issues.redhat.com/browse/${issue.key || issue.id}`,
      }));
      const selected = await vscode.window.showQuickPick(items, {
        placeHolder: "Select an issue to open",
      });
      if (selected) {
        vscode.env.openExternal(vscode.Uri.parse(selected.url));
      }
    } else {
      void getNotificationService().info(
        "No linked issues found for this meeting",
      );
    }
  }

  // Formatting helpers for meeting data
  private formatMeetingNote(note: MeetingNoteData): string {
    return formatMeetingNote(note);
  }

  private formatTranscript(
    transcript: MeetLogEntry[] | { entries?: MeetLogEntry[] },
  ): string {
    return formatTranscript(transcript);
  }

  private formatBotLog(
    log: MeetLogEntry[] | { entries?: MeetLogEntry[] },
  ): string {
    return formatBotLog(log);
  }
  private async openConfigFile() {
    console.log(
      "[CommandCenter] openConfigFile called, CONFIG_FILE:",
      CONFIG_FILE,
    );
    try {
      if (fs.existsSync(CONFIG_FILE)) {
        console.log("[CommandCenter] Config file exists, opening...");
        const doc = await vscode.workspace.openTextDocument(CONFIG_FILE);
        await vscode.window.showTextDocument(doc);
        console.log("[CommandCenter] Config file opened successfully");
      } else {
        console.log("[CommandCenter] Config file not found at:", CONFIG_FILE);
        vscode.window.showErrorMessage("Config file not found");
      }
    } catch (e) {
      console.error("[CommandCenter] openConfigFile error:", e);
      vscode.window.showErrorMessage(`Failed to open config file: ${e}`);
    }
  }

  // ============================================================================
  // Tools Management
  // ============================================================================

  // Cache for tool modules loaded via D-Bus
  private _toolModulesCache: ToolModule[] | null = null;

  /**
   * Load tool modules via D-Bus from ConfigDaemon.
   */
  private async loadToolModulesAsync(): Promise<ToolModule[]> {
    try {
      const result = await dbus.config_getToolModules();
      if (result.success && result.data) {
        const data = result.data;
        const modules: ToolModule[] = (data.modules || []).map((m) => ({
          name: m.name,
          displayName: this._formatModuleName(m.name),
          description: this._getModuleDescription(m.name),
          toolCount: m.tool_count || 0,
          tools: [],
        }));
        this._toolModulesCache = modules.sort((a, b) =>
          a.displayName.localeCompare(b.displayName),
        );
        return this._toolModulesCache;
      }
    } catch (e) {
      console.error("Failed to load tool modules via D-Bus:", e);
    }
    return this._toolModulesCache || [];
  }

  /**
   * Returns cached tool modules (synchronous access).
   * Call loadToolModulesAsync() to refresh the cache.
   */
  private getCachedToolModules(): ToolModule[] {
    return this._toolModulesCache || [];
  }

  private _formatModuleName(name: string): string {
    return formatModuleName(name);
  }

  private _getModuleDescription(name: string): string {
    return getModuleDescription(name);
  }

  private _getModuleIcon(name: string): string {
    return getModuleIcon(name);
  }
  private getPersonas(): Persona[] {
    if (!this._personasCache) {
      // Trigger async load to populate cache
      this.loadPersonasAsync().catch((e) =>
        console.error("Failed to load personas:", e),
      );
    }
    return this._personasCache || [];
  }

  /**
   * Get skills for a specific persona name.
   */
  private getSkillsForPersona(personaName: string): string[] {
    return getSkillsForPersona(personaName, this.getPersonas());
  }

  private getToolCountForPersona(personaName: string): number {
    return getToolCountForPersona(personaName, this.getPersonas());
  }
  private async loadPersonasAsync(): Promise<Persona[]> {
    try {
      const result = await dbus.config_getPersonasList();
      if (result.success && result.data) {
        const data = result.data;
        const personas: Persona[] = (data.personas || []).map((p) => {
          const fileName = p.file
            ? path.basename(p.file).replace(".yaml", "")
            : p.name;
          const isSlim = fileName.includes("-slim");
          const isInternal = ["core", "universal"].includes(fileName);
          const isAgent = fileName === "slack";

          // Calculate tool count from tools list
          const toolCount = (p.tools || []).reduce(
            (sum: number, moduleName: string) => {
              return sum + countToolsInModule(moduleName);
            },
            0,
          );

          return {
            name: p.name,
            fileName,
            description: p.description || "",
            tools: p.tools || [],
            toolCount,
            skills: p.skills || [],
            personaFile: undefined,
            isSlim,
            isInternal,
            isAgent,
          };
        });

        // Sort and cache
        this._personasCache = this.sortPersonas(personas);
        return this._personasCache;
      }
    } catch (e) {
      console.error("Failed to load personas via D-Bus:", e);
    }
    return this._personasCache || [];
  }

  /**
   * Sort personas: main personas first, then slim variants, then internal/agents.
   */
  private sortPersonas(personas: Persona[]): Persona[] {
    return sortPersonas(personas);
  }
  private getCachedPersonas(): Persona[] {
    return this._personasCache || [];
  }

  private _getPersonaIcon(name: string): string {
    return getPersonaIcon(name);
  }

  private _getPersonaColor(name: string): string {
    return getPersonaColor(name);
  }

  private _renderPersonaCards(
    personas: Persona[],
    activeAgent: { name: string },
  ): string {
    return renderPersonaCards(personas, activeAgent);
  }
  private _loadWorkspaceState(): void {
    // Trigger async D-Bus load - results will update UI when ready
    this._loadWorkspaceStateViaDBus().catch((e) => {
      debugLog(`D-Bus state load failed, using cached data: ${e}`);
    });
  }

  /**
   * Load all daemon state via D-Bus (async implementation).
   */
  private async _loadWorkspaceStateViaDBus(): Promise<void> {
    // Load all daemon states in parallel via D-Bus
    const [sessionResult, meetResult, cronResult] = await Promise.all([
      this._loadSessionStateViaDBus(),
      this._loadMeetStateViaDBus(),
      this._loadCronStateViaDBus(),
    ]);

    // Update UI state from D-Bus results
    if (sessionResult) {
      this._workspaceState = sessionResult.workspaces || {};
      this._workspaceCount =
        sessionResult.workspace_count ||
        Object.keys(this._workspaceState || {}).length;
      debugLog(`D-Bus session state: ${this._workspaceCount} workspaces`);
    }

    if (meetResult) {
      this._meetData = meetResult;
      debugLog(
        `D-Bus meet state: ${this._meetData.upcomingMeetings?.length || 0} upcoming`,
      );
    }

    if (cronResult) {
      this._cronData = cronResult;
      debugLog(`D-Bus cron state: ${this._cronData.jobs?.length || 0} jobs`);
    }

    // Sprint state is loaded separately via _loadSprintStateViaDBus()
    this._sprintIssues = [];
    this._sprintIssuesUpdated = "";

    // Ollama/slack - these don't have daemons yet, keep empty for now
    // TODO: Add to slack daemon when D-Bus interface is added
    this._ollama = {};
    this._slackChannels = [];
  }

  /**
   * Load session state via D-Bus from BotSession daemon.
   */
  private async _loadSessionStateViaDBus(): Promise<SessionStatePayload | null> {
    try {
      const result = await dbus.session_getState();

      if (result.success && result.data) {
        const data = result.data as unknown as SessionStatePayload & {
          state?: SessionStatePayload;
        };
        // Handle both direct state and wrapped {success, state} format
        return data.state || data;
      }
      debugLog(`Session D-Bus get_state failed: ${result.error}`);
      return null;
    } catch (e) {
      debugLog(`Session D-Bus error: ${errorMessage(e)}`);
      return null;
    }
  }

  /**
   * Load meet state via D-Bus from BotMeet daemon.
   */
  private async _loadMeetStateViaDBus(): Promise<Partial<MeetState> | null> {
    try {
      const result = await dbus.meet_getState();

      if (result.success && result.data) {
        // Handle both wrapped {state} and direct state payloads
        return result.data.state || (result.data as Partial<MeetState>);
      }
      debugLog(`Meet D-Bus get_state failed: ${result.error}`);
      return null;
    } catch (e) {
      debugLog(`Meet D-Bus error: ${errorMessage(e)}`);
      return null;
    }
  }

  /**
   * Load cron state via D-Bus from BotCron daemon.
   */
  private async _loadCronStateViaDBus(): Promise<Partial<CronState> | null> {
    try {
      const result = await dbus.cron_getState();

      if (result.success && result.data) {
        // Handle both wrapped {state} and direct state payloads
        return result.data.state || (result.data as Partial<CronState>);
      }
      debugLog(`Cron D-Bus get_state failed: ${result.error}`);
      return null;
    } catch (e) {
      debugLog(`Cron D-Bus error: ${errorMessage(e)}`);
      return null;
    }
  }

  /**
   * Load sprint state via D-Bus from BotSprint daemon.
   */
  private async _loadSprintStateViaDBus(): Promise<SprintDBusState | null> {
    try {
      const result = await this.queryDBus(
        "com.aiworkflow.BotSprint",
        "/com/aiworkflow/BotSprint",
        "com.aiworkflow.BotSprint",
        "CallMethod",
        [
          { type: "string", value: "get_state" },
          { type: "string", value: "{}" },
        ],
      );

      if (result.success && result.data) {
        const data = result.data as SprintDBusState & {
          state?: SprintDBusState;
        };
        return data.state || data;
      }
      debugLog(`Sprint D-Bus get_state failed: ${result.error}`);
      return null;
    } catch (e) {
      debugLog(`Sprint D-Bus error: ${errorMessage(e)}`);
      return null;
    }
  }

  /**
   * ARCHITECTURE: State is now loaded via D-Bus from daemons.
   * File watching is REMOVED - D-Bus polling handles all updates.
   *
   * The 10-second auto-refresh interval in the constructor calls
   * _loadWorkspaceState() which loads state via D-Bus from all daemons.
   */
  private _setupWorkspaceWatcher(): void {
    // File watching removed - all state comes from D-Bus now
    // The 10-second auto-refresh interval handles updates via D-Bus polling
    debugLog("State loaded via D-Bus - no file watching needed");
  }

  /**
   * Dispatch updates to UI sections.
   *
   * NOTE: RefreshCoordinator was removed - it was sending messages that were never handled
   * in the webview. UI updates now go through TabManager and tabContentUpdate messages.
   * This method is kept for backward compatibility but only updates workspaces.
   */
  private _dispatchAllUIUpdates(): void {
    // Update workspaces tab (has its own rendering logic)
    this._updateWorkspacesTab();
  }

  /**
   * Format services data for UI consumption.
   */
  private _formatServicesForUI(): ({
    name: string;
  } & Partial<ServiceStatus>)[] {
    const serviceNames = [
      "slack",
      "cron",
      "meet",
      "sprint",
      "video",
      "session",
      "config",
      "memory",
      "stats",
    ];
    const nameMap: Record<string, string> = {
      slack: "Slack Agent",
      cron: "Cron Scheduler",
      meet: "Meet Bot",
      sprint: "Sprint Bot",
      video: "Video Bot",
      session: "Session Manager",
      config: "Config Daemon",
      memory: "Memory Daemon",
      stats: "Stats Daemon",
    };
    return serviceNames.map((name) => {
      const svc = this._services[name] || {};
      return {
        name: nameMap[name] || name,
        ...svc,
      };
    });
  }

  /**
   * Tiered background sync using epoch time modulo for efficient polling.
   * Called every 1 second by the interval timer.
   *
   * STAGGERED REFRESH SCHEDULE (to avoid D-Bus request spikes):
   *
   * Second 0:  Session state only
   * Second 1:  Session state only
   * Second 2:  Session state + Slop tab (if not active)
   * Second 3:  Session state only
   * Second 4:  Session state + Meetings tab (if not active)
   * Second 5:  Session state + Active tab refresh + Badge update
   * Second 6:  Session state + Cron tab (if not active)
   * Second 7:  Session state only
   * Second 8:  Session state + Slack tab (if not active)
   * Second 9:  Session state only
   * Second 10: Session state + Active tab + Background sync (services, Ollama, MCP)
   * ... pattern repeats with staggered critical tab refreshes
   *
   * This spreads D-Bus load across time instead of bursting at specific seconds.
   */
  private _tieredBackgroundSync(): void {
    const epochSecond = Math.floor(Date.now() / 1000);
    const cycleSecond = epochSecond % 30; // 30-second cycle

    // TIER 1: Every 1 second - Session state (active session detection)
    // This is critical for showing which session is currently active
    this._loadSessionStateViaDBus()
      .then((sessionResult) => {
        if (sessionResult) {
          this._workspaceState = sessionResult.workspaces || {};
          this._workspaceCount =
            sessionResult.workspace_count ||
            Object.keys(this._workspaceState || {}).length;
          this._updateWorkspacesTab();
        }
      })
      .catch((e) => {
        debugLog(`Tiered sync: Failed to load session state: ${e}`);
      });

    // TIER 2: Every 5 seconds - Refresh active tab + update all badges
    // Fires at: 0, 5, 10, 15, 20, 25
    if (cycleSecond % 5 === 0) {
      const activeTab = this._tabManager.getTab(this._currentTab);
      if (activeTab) {
        const skillsTab = this._tabManager.getTab("skills") as
          SkillsTabView | undefined;

        // Skip re-render if Skills tab is showing the mind map (D3 simulation would restart)
        const skipForMindMap =
          this._currentTab === "skills" && skillsTab?.isMindMapActive?.();

        // Skip FULL re-render if Skills tab is showing a running workflow.
        // The workflow uses incremental CSS updates for step progress -
        // a full re-render would cause visible flickering and undo smooth transitions.
        const skipForWorkflow =
          this._currentTab === "skills" &&
          skillsTab?.skillView === "workflow" &&
          skillsTab?.detailedExecution?.status === "running";

        if (skipForMindMap) {
          debugLog("Tiered sync: Skipping re-render - mind map is active");
          this._updateAllTabBadges();
        } else if (skipForWorkflow) {
          debugLog(
            "Tiered sync: Skipping full re-render - workflow using incremental updates",
          );
          this._updateAllTabBadges();
        } else {
          this._logActivity(`Refreshing ${this._currentTab}`);
          activeTab
            .loadData()
            .then(() => {
              this._triggerTabRerender();
              this._updateAllTabBadges();
            })
            .catch((e) => {
              debugLog(
                `Tiered sync: Failed to refresh active tab ${this._currentTab}: ${e}`,
              );
            });
        }
      } else {
        // Still update badges even if no active tab
        this._updateAllTabBadges();
      }
    }

    // TIER 3: Every 10 seconds - Background sync (services, Ollama, MCP)
    // Fires at: 0, 10, 20 - but OFFSET by 1 second to avoid collision with Tier 2
    if (cycleSecond === 1 || cycleSecond === 11 || cycleSecond === 21) {
      this._backgroundSync();
    }

    // TIER 4: Staggered critical tab refresh (one tab per designated second)
    // Each critical tab gets refreshed once per 30-second cycle, spread out
    // This prevents D-Bus request spikes
    this._refreshStaggeredTab(cycleSecond);
  }

  /**
   * Refresh a single critical tab based on the current cycle second.
   * Spreads tab refreshes across the 30-second cycle to avoid D-Bus spikes.
   *
   * Schedule:
   *   Second 2:  slop
   *   Second 4:  meetings
   *   Second 6:  cron
   *   Second 8:  slack
   *   Second 12: services
   *   Second 14: inference
   *   Second 16: slop (2nd refresh for running scans)
   *   Second 18: skills (skill list rarely changes, 30s is enough)
   *   Second 20: personas
   *   Second 22: meetings (2nd refresh for active meetings)
   *   Second 24: tools
   */
  private _refreshStaggeredTab(cycleSecond: number): void {
    const schedule: Record<number, string> = {
      2: "slop",
      4: "meetings",
      6: "cron",
      8: "slack",
      12: "services",
      14: "inference",
      16: "slop", // Extra refresh for slop (running scans need updates)
      18: "skills", // Skills list rarely changes, 30s refresh is enough
      20: "personas", // Personas list from config daemon
      22: "meetings", // Extra refresh for meetings (active meetings need updates)
      24: "tools", // Tool modules from config daemon
    };

    const tabId = schedule[cycleSecond];
    if (!tabId) return;

    // Skip if this is the active tab (already refreshed every 5 seconds)
    if (tabId === this._currentTab) {
      debugLog(`Staggered refresh: Skipping ${tabId} (active tab)`);
      return;
    }

    const tab = this._tabManager.getTab(tabId);
    if (tab) {
      debugLog(
        `Staggered refresh: Loading ${tabId} at cycle second ${cycleSecond}`,
      );
      this._logActivity(`Syncing ${tabId}`);
      tab
        .loadData()
        .then(() => {
          // Update badges after this tab loads
          this._updateAllTabBadges();
        })
        .catch((e) => {
          debugLog(`Staggered refresh: Failed to refresh ${tabId}: ${e}`);
        });
    }
  }

  /**
   * Log an activity message to the header activity log.
   * Shows the user what background refreshes are happening.
   */
  private _logActivity(message: string): void {
    if (this._panel) {
      this._panel.webview.postMessage({
        command: "activityLog",
        text: message,
      });
    }
  }

  /**
   * Update all tab badges by sending badge data to the webview.
   * This is lightweight - just reads cached state from tabs.
   */
  private _updateAllTabBadges(): void {
    const badges = this._tabManager.getAllBadges();
    if (this._panel) {
      this._panel.webview.postMessage({
        command: "updateBadges",
        badges: badges,
      });
    }
  }

  /**
   * Full background refresh - reloads ALL data from cache and D-Bus.
   * Called every 10 seconds by _tieredBackgroundSync(), and also used for
   * manual refresh requests (user clicks refresh button) or after user actions.
   *
   * ARCHITECTURE: All daemon state is loaded via D-Bus polling.
   * No file watching or sync processes are used.
   */
  private _backgroundSync(): void {
    this._logActivity("Background sync");

    // Clear personas cache to ensure fresh data on next access
    this._personasCache = null;

    // Just reload from file and update UI - no sync process spawning
    this._loadWorkspaceState();
    void this.update(false);
    void this.getInferenceStats();

    // Also refresh service status via D-Bus
    // This is async but we don't need to wait - it will dispatch its own UI update when done
    this._refreshServicesViaDBus().catch((e) => {
      debugLog(`Failed to refresh services via D-Bus: ${e}`);
    });

    // Refresh Ollama status via systemd
    this.refreshOllamaStatus().catch((e) => {
      debugLog(`Failed to refresh Ollama status: ${e}`);
    });

    // Refresh MCP server status
    this.checkMCPServerStatus().catch((e) => {
      debugLog(`Failed to check MCP status: ${e}`);
    });
  }

  /**
   * Refresh service status by querying D-Bus directly.
   * Updates this._services which is used by _formatServicesForUI().
   */
  private async _refreshServicesViaDBus(): Promise<void> {
    debugLog(
      `_refreshServicesViaDBus: Starting refresh for ${DBUS_SERVICES.length} services`,
    );

    for (const service of DBUS_SERVICES) {
      try {
        debugLog(`_refreshServicesViaDBus: Querying ${service.service}`);
        const result = await this.queryDBus(
          service.service,
          service.path,
          service.interface,
          "GetStatus",
        );
        debugLog(
          `_refreshServicesViaDBus: ${service.service} result: success=${result.success}, data=${JSON.stringify(result.data)?.substring(0, 100)}`,
        );

        // Map D-Bus service name to our internal key
        const keyMap: Record<string, string> = {
          "com.aiworkflow.BotSlack": "slack",
          "com.aiworkflow.BotCron": "cron",
          "com.aiworkflow.BotMeet": "meet",
          "com.aiworkflow.BotSprint": "sprint",
          "com.aiworkflow.BotSession": "session",
          "com.aiworkflow.BotVideo": "video",
          "com.aiworkflow.BotConfig": "config",
          "com.aiworkflow.Memory": "memory",
          "com.aiworkflow.BotStats": "stats",
        };
        const key = keyMap[service.service];
        if (key) {
          if (result.success) {
            this._services[key] = { running: true, status: result.data };
            debugLog(`_refreshServicesViaDBus: Set ${key} to running=true`);
          } else {
            this._services[key] = { running: false, error: result.error };
            debugLog(
              `_refreshServicesViaDBus: Set ${key} to running=false, error=${result.error}`,
            );
          }
        }
      } catch (e) {
        // Service not available - mark as not running
        debugLog(
          `_refreshServicesViaDBus: Exception for ${service.service}: ${e}`,
        );
        const keyMap: Record<string, string> = {
          "com.aiworkflow.BotSlack": "slack",
          "com.aiworkflow.BotCron": "cron",
          "com.aiworkflow.BotMeet": "meet",
          "com.aiworkflow.BotSprint": "sprint",
          "com.aiworkflow.BotSession": "session",
          "com.aiworkflow.BotVideo": "video",
          "com.aiworkflow.BotConfig": "config",
          "com.aiworkflow.Memory": "memory",
          "com.aiworkflow.BotStats": "stats",
        };
        const key = keyMap[service.service];
        if (key) {
          this._services[key] = {
            running: false,
            error: "Service not available",
          };
        }
      }
    }

    debugLog(
      `_refreshServicesViaDBus: Final this._services = ${JSON.stringify(this._services)}`,
    );
    // Dispatch UI update with new service status
    this._dispatchAllUIUpdates();
  }

  /**
   * Refresh sessions via D-Bus from the Session daemon.
   *
   * ARCHITECTURE: Session state is loaded via D-Bus polling.
   */
  private async _syncAndRefreshSessions(): Promise<void> {
    // Show loading state briefly
    this._panel.webview.postMessage({
      command: "updateSessionsLoading",
      loading: true,
    });

    // Reload from file and refresh UI
    this._loadWorkspaceState();
    this._updateWorkspacesTab();

    this._panel.webview.postMessage({
      command: "updateSessionsLoading",
      loading: false,
    });
  }

  /**
   * Trigger a re-render of the active tab's content.
   * Called when a tab's internal state changes (e.g., view mode toggle).
   *
   * Throttled to prevent flickering - rapid calls within _rerenderThrottleMs
   * are coalesced. The render always uses the latest state when it fires.
   */
  private _triggerTabRerender(): void {
    if (!this._panel.webview) {
      debugLog("_triggerTabRerender: No webview, skipping");
      return;
    }

    // If a render is already scheduled, skip - it will pick up latest state
    if (this._rerenderThrottleTimer) {
      debugLog("_triggerTabRerender: throttled (render already scheduled)");
      return;
    }

    this._rerenderThrottleTimer = setTimeout(() => {
      this._rerenderThrottleTimer = null;
      this._doTabRerender();
    }, this._rerenderThrottleMs);
  }

  /**
   * Perform the actual tab re-render (called by throttled _triggerTabRerender).
   */
  private _doTabRerender(): void {
    if (!this._panel.webview) {
      debugLog("_doTabRerender: No webview, skipping");
      return;
    }

    // Get the active tab's content and send it to the webview
    const activeTabId = this._tabManager.getActiveTabId();
    const activeTab = this._tabManager.getActiveTab();
    debugLog(
      `_doTabRerender: activeTabId=${activeTabId}, _currentTab=${this._currentTab}`,
    );

    // Use _currentTab as fallback if TabManager's activeTabId is out of sync
    const targetTabId = this._currentTab || activeTabId;
    const targetTab = this._tabManager.getTab(targetTabId) || activeTab;

    if (!targetTab) {
      debugLog("_doTabRerender: No target tab found");
      return;
    }

    try {
      // Use getContent() to get just the inner content, not the wrapper div
      // The webview already has the wrapper div with id="${tabId}"
      const content = targetTab.getContent();
      const styles = targetTab.getStyles();
      const script = targetTab.getScript();

      debugLog(
        `_doTabRerender: Tab ${targetTab.getId()}, content length: ${content?.length || 0}, script length: ${script?.length || 0}`,
      );

      // Log first 200 chars of content for debugging
      if (content) {
        debugLog(
          `_doTabRerender: Content preview: ${content.substring(0, 200).replace(/\n/g, " ")}...`,
        );
      }

      this._panel.webview.postMessage({
        type: "tabContentUpdate",
        tabId: targetTab.getId(),
        content,
        styles,
        script,
      });
      debugLog("_doTabRerender: Message sent");
    } catch (err) {
      debugLog(`_doTabRerender: Error - ${err}`);
    }
  }

  private _updateWorkspacesTab(): void {
    if (this._panel.webview) {
      this._panel.webview.postMessage({
        type: "updateWorkspaces",
        workspaces: this._workspaceState,
        count: this._workspaceCount,
        totalSessions: this._getTotalSessionCount(),
        uniquePersonas: this._getUniquePersonaCount(),
        uniqueProjects: this._getUniqueProjectCount(),
        groupBy: this._sessionGroupBy,
        // Always send pre-rendered HTML to ensure consistency
        renderedHtml: this._renderWorkspaces(),
      });
    }
  }

  private _updatePersonasTab(): void {
    if (this._panel.webview) {
      this._panel.webview.postMessage({
        type: "updatePersonas",
        viewMode: this._personaViewMode,
      });
    }
  }

  private _getUniquePersonaCount(): number {
    if (!this._workspaceState) return 0;
    const personas = new Set<string>();
    Object.values(this._workspaceState).forEach((ws) => {
      // Count personas from all sessions
      Object.values(ws.sessions || {}).forEach((session) => {
        if (session.persona) personas.add(session.persona);
      });
    });
    return personas.size;
  }

  private _getUniqueProjectCount(): number {
    if (!this._workspaceState) return 0;
    const projects = new Set<string>();
    Object.values(this._workspaceState).forEach((ws) => {
      // Count workspace-level project
      if (ws.project) projects.add(ws.project);
      // Also count per-session projects (sessions can have different projects)
      Object.values(ws.sessions || {}).forEach((session) => {
        if (session.project) projects.add(session.project);
      });
    });
    return projects.size;
  }

  private _getTotalSessionCount(): number {
    // Only count initialized MCP sessions
    let count = 0;
    if (this._workspaceState) {
      Object.values(this._workspaceState).forEach((ws) => {
        count += Object.keys(ws.sessions || {}).length;
      });
    }
    return count;
  }

  private _getWorkspaceRenderContext(): WorkspaceRenderContext {
    return {
      workspaceState: this._workspaceState,
      sessionViewMode: this._sessionViewMode,
      getSkillsForPersona: (name) => this.getSkillsForPersona(name),
      getToolCountForPersona: (name) => this.getToolCountForPersona(name),
    };
  }

  private _renderWorkspaces(): string {
    return renderWorkspaces(this._getWorkspaceRenderContext());
  }
  private _viewWorkspaceTools(uri: string): void {
    if (!this._workspaceState || !this._workspaceState[uri]) {
      vscode.window.showWarningMessage(`Workspace not found: ${uri}`);
      return;
    }

    const ws = this._workspaceState[uri];
    const activeSession = ws.active_session_id
      ? ws.sessions[ws.active_session_id]
      : null;
    const persona = activeSession?.persona || "developer";
    let toolCount =
      activeSession?.tool_count ?? activeSession?.active_tools?.length ?? 0;
    if (toolCount === 0) {
      toolCount = this.getToolCountForPersona(persona);
    }

    // Show info about tools (we no longer store the full list)
    vscode.window.showInformationMessage(
      `${persona} persona has ${toolCount} tools loaded. Use tool_list() in chat to see them.`,
    );
  }

  private async _switchToWorkspace(uri: string): Promise<void> {
    if (!this._workspaceState || !this._workspaceState[uri]) {
      vscode.window.showWarningMessage(`Workspace not found: ${uri}`);
      return;
    }

    const folderPath = uri.replace("file://", "");

    // Check if folder exists
    if (!fs.existsSync(folderPath)) {
      vscode.window.showWarningMessage(`Folder not found: ${folderPath}`);
      return;
    }

    // Open the folder in a new window
    const folderUri = vscode.Uri.file(folderPath);
    await vscode.commands.executeCommand("vscode.openFolder", folderUri, {
      forceNewWindow: false,
    });
  }

  private async _viewMeetingNotes(sessionId: string): Promise<void> {
    return viewMeetingNotes(this._getActionContext(), sessionId);
  }
  private async _changeWorkspacePersona(
    uri: string,
    persona: string,
  ): Promise<void> {
    if (!this._workspaceState || !this._workspaceState[uri]) {
      vscode.window.showWarningMessage(`Workspace not found: ${uri}`);
      return;
    }

    const ws = this._workspaceState[uri];
    const project = ws.project || "unknown";
    const activeSession = ws.active_session_id
      ? ws.sessions[ws.active_session_id]
      : null;
    const currentPersona = activeSession?.persona || "none";

    // Show notification that persona change was requested
    vscode.window.showInformationMessage(
      `Persona change requested for ${project}: ${currentPersona} → ${persona}. ` +
        `Use persona_load("${persona}") in the chat to apply.`,
    );

    // Note: Actually changing the persona requires calling the MCP server
    // which should be done through the chat interface. This UI just shows
    // the current state and provides a hint about how to change it.
  }

  private async _copySessionId(sessionId: string): Promise<void> {
    try {
      await vscode.env.clipboard.writeText(sessionId);
      vscode.window.showInformationMessage(
        `Session ID copied: ${sessionId}. Search for this in your Cursor chat history to find the session.`,
      );
    } catch (error) {
      vscode.window.showErrorMessage(`Failed to copy session ID: ${error}`);
    }
  }

  private async _openChatSession(
    sessionId: string,
    sessionName?: string,
  ): Promise<void> {
    try {
      // Import chat utilities
      const { getChatNameById, sendEnter, sleep } = await import("./chatUtils");

      // Get chat name from database
      const chatName = getChatNameById(sessionId) || sessionName;
      console.log(
        `[CommandCenter] _openChatSession called - sessionId: ${sessionId}, sessionName: ${sessionName}, resolved chatName: ${chatName}`,
      );

      // Open Quick Open with the chat name
      const searchQuery = chatName ? `chat:${chatName}` : "chat:";
      console.log(
        `[CommandCenter] Opening Quick Open with query: "${searchQuery}"`,
      );
      await vscode.commands.executeCommand(
        "workbench.action.quickOpen",
        searchQuery,
      );

      // Wait for Quick Open to populate results (500ms is more reliable than 250ms)
      console.log(
        `[CommandCenter] Waiting 500ms for Quick Open to populate...`,
      );
      await sleep(500);

      // Send Enter to select the first result
      console.log(`[CommandCenter] Sending Enter via ydotool...`);
      const enterResult = sendEnter();
      console.log(`[CommandCenter] sendEnter() returned: ${enterResult}`);

      if (!enterResult) {
        console.error(
          `[CommandCenter] sendEnter() failed - ydotool may not be running or socket not available`,
        );
      }

      if (chatName) {
        console.log(`[CommandCenter] Opening chat: "${chatName}"`);
      }
    } catch (error) {
      console.error(`[CommandCenter] _openChatSession error:`, error);
      vscode.window.showErrorMessage(`Failed to open chat: ${error}`);
    }
  }

  /**
   * Search sessions via D-Bus Session Daemon
   */
  private async _searchSessions(query: string): Promise<void> {
    if (!query || query.trim().length === 0) {
      this._panel.webview.postMessage({
        type: "searchResults",
        results: [],
        query: "",
        error: null,
      });
      return;
    }

    try {
      // Call D-Bus to search chats
      const result = await dbus.session_searchChats(query, 20);

      if (result.success && result.data) {
        const data = result.data;
        const searchResult = typeof data === "string" ? JSON.parse(data) : data;
        this._panel.webview.postMessage({
          type: "searchResults",
          results: searchResult.results || [],
          query: query,
          totalFound: searchResult.total_found || 0,
          error: searchResult.error || null,
        });
      } else {
        // D-Bus call failed - daemon might not be running
        // Fall back to local search of session names
        this._searchSessionsLocal(query);
      }
    } catch (error) {
      debugLog(
        `Search via D-Bus failed: ${error}, falling back to local search`,
      );
      this._searchSessionsLocal(query);
    }
  }

  /**
   * Local fallback search - searches session names only (no chat content)
   */
  private _searchSessionsLocal(query: string): void {
    const queryLower = query.toLowerCase();
    const results: SessionSearchResult[] = [];

    if (this._workspaceState) {
      for (const [uri, ws] of Object.entries(this._workspaceState)) {
        const sessions = ws.sessions || {};
        for (const [sid, session] of Object.entries(sessions)) {
          const sess = session;
          const name = sess.name || "";
          const issueKey = sess.issue_key || "";

          if (
            name.toLowerCase().includes(queryLower) ||
            issueKey.toLowerCase().includes(queryLower)
          ) {
            results.push({
              session_id: sid,
              name: name || `Session ${sid.substring(0, 8)}`,
              project: sess.project || ws.project || "unknown",
              workspace_uri: uri,
              name_match: true,
              content_matches: [],
              match_count: 0,
              last_updated: sess.last_activity,
            });
          }
        }
      }
    }

    this._panel.webview.postMessage({
      type: "searchResults",
      results: results,
      query: query,
      totalFound: results.length,
      error: null,
      isLocalSearch: true,
    });
  }

  /**
   * Trigger immediate refresh via D-Bus Session Daemon
   */
  private async _triggerImmediateRefresh(): Promise<void> {
    try {
      const result = await dbus.session_refreshNow();

      if (result.success) {
        debugLog("Triggered immediate refresh via D-Bus");
        // The daemon will update its state, and the next D-Bus poll will pick it up
      } else {
        // Daemon not running, fall back to direct sync
        debugLog("D-Bus refresh failed, falling back to direct sync");
        await this._syncAndRefreshSessions();
      }
    } catch (error) {
      debugLog(`D-Bus refresh failed: ${error}, falling back to direct sync`);
      await this._syncAndRefreshSessions();
    }
  }

  /**
   * Run a skill in a new chat session
   * Creates a new chat, sends the skill_run command, and auto-submits
   */
  private async _runSkillInNewChat(skillName: string): Promise<void> {
    try {
      const { createNewChat } = await import("./chatUtils");

      // Build the skill command
      const command = `skill_run("${skillName}")`;

      // Create a new chat with the skill command
      // Title will be the skill name for easy identification
      const skillLabel = skillName
        .split("_")
        .map((word: string) => word.charAt(0).toUpperCase() + word.slice(1))
        .join(" ");

      logger.log(`Running skill "${skillName}" in new chat`);

      const chatId = await createNewChat({
        message: command,
        title: `Skill: ${skillLabel}`,
        autoSubmit: true,
        delay: 150,
      });

      if (chatId) {
        logger.log(`Created new chat ${chatId} for skill ${skillName}`);
      } else {
        // Fallback: copy to clipboard
        await vscode.env.clipboard.writeText(command);
        vscode.window.showInformationMessage(
          `Skill command copied to clipboard. Paste in a new chat to run: ${command}`,
        );
      }
    } catch (error) {
      logger.log(`Failed to run skill in new chat: ${error}`);
      // Fallback: use the existing runSkillByName command
      vscode.commands.executeCommand("aa-workflow.runSkillByName", skillName);
    }
  }

  /**
   * Remove a workspace from tracking via D-Bus.
   *
   * ARCHITECTURE: State modifications go through D-Bus to the daemon.
   * The session daemon owns the workspace state.
   */
  private async _removeWorkspace(uri: string): Promise<void> {
    if (!this._workspaceState || !this._workspaceState[uri]) {
      vscode.window.showWarningMessage(`Workspace not found: ${uri}`);
      return;
    }

    const ws = this._workspaceState[uri];
    const project = ws.project || uri;

    // Confirm removal
    const result = await vscode.window.showWarningMessage(
      `Remove workspace "${project}" from tracking?`,
      { modal: true },
      "Remove",
    );

    if (result === "Remove") {
      try {
        // Remove via D-Bus - session daemon owns the state
        const dbusResult = await dbus.session_removeWorkspace(uri);

        const data = dbusResult.data as
          { success?: boolean; error?: string } | undefined;
        if (dbusResult.success && data?.success) {
          // Update local state from D-Bus response
          delete this._workspaceState[uri];
          this._workspaceCount = Object.keys(this._workspaceState).length;
          vscode.window.showInformationMessage(`Removed workspace: ${project}`);
        } else {
          const errorMsg = data?.error || dbusResult.error || "Unknown error";
          vscode.window.showErrorMessage(
            `Failed to remove workspace: ${errorMsg}`,
          );
        }
      } catch (error) {
        vscode.window.showErrorMessage(`Failed to remove workspace: ${error}`);
      }

      // Update UI
      this._updateWorkspacesTab();
      await this.update(false);
    }
  }

  private async loadPersona(personaName: string) {
    try {
      const { createNewChat } = await import("./chatUtils");
      const command = `agent_load("${personaName}")`;

      // Use createNewChat which handles clipboard, paste, and ydotool Enter
      const chatId = await createNewChat({
        message: command,
        title: `${personaName} persona`,
        autoSubmit: true, // Will send Enter via ydotool
      });

      if (chatId) {
        vscode.window.showInformationMessage(
          `🚀 Loading ${personaName} persona...`,
        );
      } else {
        // Fallback: copy to clipboard
        await vscode.env.clipboard.writeText(command);
        vscode.window.showInformationMessage(
          `📋 Copied to clipboard: ${command} - Open a new chat and paste to load the persona.`,
        );
      }
    } catch (e) {
      vscode.window.showErrorMessage(`Failed to load persona: ${e}`);
    }
  }

  private async openPersonaFile(personaName: string) {
    try {
      const workspaceRoot =
        vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ||
        path.join(os.homedir(), "src", "redhat-ai-workflow");
      const personaFile = path.join(
        workspaceRoot,
        "personas",
        `${personaName}.yaml`,
      );

      if (fs.existsSync(personaFile)) {
        const doc = await vscode.workspace.openTextDocument(personaFile);
        await vscode.window.showTextDocument(doc);
      } else {
        vscode.window.showErrorMessage(
          `Persona file not found: ${personaFile}`,
        );
      }
    } catch (e) {
      vscode.window.showErrorMessage(`Failed to open persona file: ${e}`);
    }
  }

  private getActiveAgent(): { name: string; tools: string[] } {
    // Return cached value synchronously - use getActiveAgentAsync for fresh data
    return this._activeAgentCache || { name: "developer", tools: [] };
  }

  private _activeAgentCache: { name: string; tools: string[] } | null = null;

  private async getActiveAgentAsync(): Promise<{
    name: string;
    tools: string[];
  }> {
    try {
      // Get active agent from memory via D-Bus
      const workResult = await dbus.memory_getCurrentWork();
      let agentName = "developer"; // Default

      if (workResult.success && workResult.data) {
        const work = (workResult.data.work || workResult.data) as {
          active_agent?: string;
          persona?: string;
        };
        agentName = work?.active_agent || work?.persona || "developer";
      }

      // Get persona tools via D-Bus
      const personaResult = await dbus.config_getPersonaDefinition(agentName);
      if (personaResult.success && personaResult.data) {
        const persona = personaResult.data.persona || personaResult.data;
        const tools = persona?.tools || [];
        this._activeAgentCache = { name: agentName, tools };
        return this._activeAgentCache;
      }

      this._activeAgentCache = { name: agentName, tools: [] };
      return this._activeAgentCache;
    } catch {
      return { name: "unknown", tools: [] };
    }
  }

  // ============================================================================
  // Update / Render
  // ============================================================================

  public async update(forceFullRender: boolean = false) {
    // Use modular HTML generation
    debugLog(`update() called, forceFullRender: ${forceFullRender}`);
    try {
      await this.updateModular(forceFullRender);
      debugLog("update() completed successfully");
    } catch (err) {
      debugLog(`update() failed: ${err}`);
    }
  }

  /**
   * Update using the modular HTML generator.
   * This is the new, cleaner approach that uses external CSS/JS files and tab classes.
   * Call this instead of update() to use the modular system.
   */
  public async updateModular(forceFullRender: boolean = false) {
    debugLog("updateModular() starting...");

    // Load stats via D-Bus
    debugLog("Loading stats...");
    const stats = await this.loadStatsAsync();
    debugLog(`Stats loaded: ${stats ? "yes" : "no"}`);

    // On first render or forced, do full HTML render using modular generator
    if (forceFullRender || !this._panel.webview.html) {
      debugLog(
        `Generating full HTML (forceFullRender: ${forceFullRender}, hasHtml: ${!!this._panel.webview.html})`,
      );
      try {
        const html = await this._getHtmlForWebviewModular(stats);
        debugLog(
          `Got HTML from generator, length: ${html?.length ?? "undefined"}`,
        );
        if (html && html.length > 0) {
          this._panel.webview.html = html;
          debugLog(
            `Webview HTML set successfully, verified length: ${this._panel.webview.html?.length ?? "undefined"}`,
          );
        } else {
          debugLog(`ERROR: HTML is empty or undefined!`);
        }
      } catch (err) {
        debugLog(`ERROR generating HTML: ${err}`);
      }
    } else {
      // For subsequent updates, refresh the active tab's data and send update
      await this._tabManager.loadActiveTabData();

      // Send data update to webview
      const lifetime = stats?.lifetime || {
        tool_calls: 0,
        skill_executions: 0,
        sessions: 0,
      };
      this._panel.webview.postMessage({
        type: "dataUpdate",
        stats: {
          toolCalls: lifetime.tool_calls,
          skillExecutions: lifetime.skill_executions,
          sessions: lifetime.sessions,
        },
        badges: this._tabManager.getAllBadges(),
      });
    }
  }

  private async _getHtmlForWebviewModular(
    stats: AgentStats | null,
  ): Promise<string> {
    if (!this._htmlGenerator) {
      debugLog("ERROR: HtmlGenerator not initialized!");
      return "<html><body>Error: HtmlGenerator not initialized</body></html>";
    }

    // Load data for all tabs
    debugLog("Loading data for all tabs...");
    try {
      await this._tabManager.loadAllData();
      debugLog("Tab data loaded successfully");
    } catch (err) {
      debugLog(`Error loading tab data: ${err}`);
    }

    // Get header stats from the stats object
    const lifetime = stats?.lifetime || {
      tool_calls: 0,
      skill_executions: 0,
      sessions: 0,
    };

    debugLog(
      `Generating HTML with stats: tool_calls=${lifetime.tool_calls}, skill_executions=${lifetime.skill_executions}, sessions=${lifetime.sessions}`,
    );
    const html = this._htmlGenerator.generateHtml({
      toolCalls: lifetime.tool_calls,
      skillExecutions: lifetime.skill_executions,
      sessions: lifetime.sessions ?? 0,
    });

    debugLog(`Generated HTML length: ${html.length}`);
    if (html.length < 1000) {
      debugLog(
        `WARNING: HTML seems too short! Content: ${html.substring(0, 500)}`,
      );
    }

    return html;
  }
}

// ============================================================================
// Registration
// ============================================================================

let commandCenterPanel: CommandCenterPanel | undefined;

export function getCommandCenterPanel(): CommandCenterPanel | undefined {
  // Return the static panel if it exists (handles both command-opened and revived panels)
  // The module-level variable may be undefined if the panel was revived from a previous session
  return commandCenterPanel ?? CommandCenterPanel.currentPanel;
}

export function registerCommandCenter(
  context: vscode.ExtensionContext,
  dataProvider: WorkflowDataProvider,
) {
  // Register command to open Command Center
  context.subscriptions.push(
    vscode.commands.registerCommand(
      "aa-workflow.openCommandCenter",
      (initialTab?: string) => {
        commandCenterPanel = CommandCenterPanel.createOrShow(
          context.extensionUri,
          dataProvider,
          initialTab,
        );
      },
    ),
  );

  // Convenience commands for specific tabs
  context.subscriptions.push(
    vscode.commands.registerCommand("aa-workflow.openSkillsTab", () => {
      commandCenterPanel = CommandCenterPanel.createOrShow(
        context.extensionUri,
        dataProvider,
        "skills",
      );
    }),
  );

  context.subscriptions.push(
    vscode.commands.registerCommand("aa-workflow.openServicesTab", () => {
      commandCenterPanel = CommandCenterPanel.createOrShow(
        context.extensionUri,
        dataProvider,
        "services",
      );
    }),
  );

  context.subscriptions.push(
    vscode.commands.registerCommand("aa-workflow.openMemoryTab", () => {
      commandCenterPanel = CommandCenterPanel.createOrShow(
        context.extensionUri,
        dataProvider,
        "memory",
      );
    }),
  );

  context.subscriptions.push(
    vscode.commands.registerCommand("aa-workflow.openCronTab", () => {
      commandCenterPanel = CommandCenterPanel.createOrShow(
        context.extensionUri,
        dataProvider,
        "cron",
      );
    }),
  );
}

/**
 * Register the Command Center serializer early in activation.
 * This MUST be called before any other initialization to ensure VS Code
 * can restore panels properly after a restart.
 */
export function registerCommandCenterSerializer(
  context: vscode.ExtensionContext,
  dataProvider: WorkflowDataProvider,
) {
  debugLog(
    "registerCommandCenterSerializer() - registering serializer early...",
  );
  context.subscriptions.push(
    vscode.window.registerWebviewPanelSerializer("aaCommandCenter", {
      async deserializeWebviewPanel(webviewPanel: vscode.WebviewPanel) {
        debugLog("Serializer deserializeWebviewPanel called - reviving panel");
        CommandCenterPanel.revive(
          webviewPanel,
          context.extensionUri,
          dataProvider,
        );
        debugLog("Serializer deserializeWebviewPanel - revive complete");
      },
    }),
  );
  debugLog("registerCommandCenterSerializer() - serializer registered");
}

/**
 * Check if there's a Command Center panel that needs reconnection.
 * This handles the case where VS Code restored a panel before our serializer was ready.
 */
export function ensureCommandCenterConnected() {
  debugLog("ensureCommandCenterConnected() called");
  // If we already have a currentPanel, we're good
  if (CommandCenterPanel.currentPanel) {
    debugLog("ensureCommandCenterConnected() - panel already connected");
    return;
  }

  // Check if there's a visible Command Center panel that we need to reconnect to
  // Unfortunately VS Code doesn't provide a way to enumerate existing webview panels,
  // so we can't directly reconnect. The best we can do is ensure the serializer is
  // registered and hope VS Code calls it.
  debugLog(
    "ensureCommandCenterConnected() - no panel connected, serializer should handle restoration",
  );
}
