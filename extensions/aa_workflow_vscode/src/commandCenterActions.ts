/**
 * Interactive webview action handlers for Create Session, Performance,
 * Chat Launcher testing, and Meeting Notes viewing.
 */

import * as vscode from "vscode";
import * as fs from "fs";
import * as path from "path";
import * as os from "os";
import { spawnSync } from "child_process";
import type {
  ChatSession,
  MeetingReference,
  WorkspaceExportedState,
} from "./data/types";
import { dbus } from "./dbusClient";
import { createLogger } from "./logger";
import {
  type ComposerEntry,
  type CreateSessionMessage,
  type McpToolResponse,
  type SessionSummary,
  errorMessage,
  resolveSqlite3Path,
} from "./commandCenterTypes";

const logger = createLogger("CommandCenter");

function debugLog(msg: string): void {
  logger.log(msg);
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export interface ActionContext {
  panel: vscode.WebviewPanel;
  workspaceState: WorkspaceExportedState | null;
  dispatchAllUIUpdates: () => void;
  callMcpTool: (
    toolName: string,
    args: Record<string, unknown>,
  ) => Promise<McpToolResponse>;
  loadCursorSessions: () => SessionSummary[];
  loadClaudeSessions: () => SessionSummary[];
  loadGeminiSessions: () => SessionSummary[];
}

export async function handleCreateSessionAction(
  ctx: ActionContext,
  action: string,
  message: CreateSessionMessage,
) {
  try {
    switch (action) {
      case "autoContext":
        // Auto-populate context based on issue key
        if (message.issueKey) {
          // Send loading state to webview
          ctx.panel?.webview.postMessage({
            command: "jiraLoading",
            issueKey: message.issueKey,
          });

          try {
            // Call Jira tool via MCP to get issue details
            const result = await ctx.callMcpTool("jira_get_issue", {
              issue_key: message.issueKey,
            });
            if (result && !result.error) {
              ctx.panel?.webview.postMessage({
                command: "jiraData",
                issueKey: message.issueKey,
                data: result,
              });
            } else {
              ctx.panel?.webview.postMessage({
                command: "jiraError",
                issueKey: message.issueKey,
                error: result?.error || "Failed to fetch issue",
              });
            }
          } catch (e) {
            ctx.panel?.webview.postMessage({
              command: "jiraError",
              issueKey: message.issueKey,
              error: errorMessage(e),
            });
          }
        }
        break;

      case "searchSlack":
        // Search Slack messages
        if (message.query) {
          try {
            const result = await ctx.callMcpTool("slack_search_messages", {
              query: message.query,
              limit: 10,
            });
            ctx.panel?.webview.postMessage({
              command: "slackResults",
              query: message.query,
              results: result?.messages || [],
            });
          } catch (e) {
            vscode.window.showErrorMessage(
              `Slack search failed: ${errorMessage(e)}`,
            );
          }
        }
        break;

      case "searchCode":
        // Search code using vector search
        if (message.query) {
          try {
            const result = await ctx.callMcpTool("code_search", {
              query: message.query,
              limit: 5,
            });
            ctx.panel?.webview.postMessage({
              command: "codeResults",
              query: message.query,
              results: result?.results || [],
            });
          } catch (e) {
            vscode.window.showErrorMessage(
              `Code search failed: ${errorMessage(e)}`,
            );
          }
        }
        break;

      case "selectPersona":
        // Persona selected - load tools for that persona via D-Bus
        if (message.personaId) {
          debugLog(`[CreateSession] Persona selected: ${message.personaId}`);
          try {
            const result = await dbus.config_getPersonaDefinition(
              message.personaId,
            );
            if (result.success && result.data) {
              const personaData = result.data.persona || result.data;
              const tools = personaData?.tools || [];
              ctx.panel?.webview.postMessage({
                command: "personaTools",
                personaId: message.personaId,
                tools: tools,
              });
            }
          } catch (e) {
            debugLog(
              `[CreateSession] Failed to load persona tools: ${errorMessage(e)}`,
            );
          }
        }
        break;

      case "loadSessions":
        // Load external sessions (Cursor, Claude Console, and Gemini)
        try {
          const cursorSessions = ctx.loadCursorSessions();
          const claudeSessions = ctx.loadClaudeSessions();
          const geminiSessions = ctx.loadGeminiSessions();
          ctx.panel?.webview.postMessage({
            command: "externalSessions",
            cursor: cursorSessions,
            claude: claudeSessions,
            gemini: geminiSessions,
          });
        } catch (e) {
          debugLog(
            `[CreateSession] Failed to load sessions: ${errorMessage(e)}`,
          );
        }
        break;

      case "stopLoop":
        // Stop a Ralph Wiggum loop
        if (message.sessionId && /^[a-zA-Z0-9_-]+$/.test(message.sessionId)) {
          const loopsDir = path.join(
            os.homedir(),
            ".config",
            "aa-workflow",
            "ralph_loops",
          );
          const targetName = `session_${message.sessionId}.json`;
          if (
            fs.existsSync(loopsDir) &&
            fs.readdirSync(loopsDir).includes(targetName)
          ) {
            fs.unlinkSync(`${loopsDir}${path.sep}${targetName}`);
            vscode.window.showInformationMessage(
              `Stopped loop for session ${message.sessionId}`,
            );
            ctx.dispatchAllUIUpdates();
          }
        }
        break;

      case "createSession":
        // Create a new session with the configured context
        if (message.config) {
          const config = message.config;
          debugLog(
            `[CreateSession] Creating session with config: ${JSON.stringify(config)}`,
          );

          // If Ralph Wiggum is enabled, set up the loop
          if (config.ralph?.enabled) {
            const loopsDir = path.join(
              os.homedir(),
              ".config",
              "aa-workflow",
              "ralph_loops",
            );
            if (!fs.existsSync(loopsDir)) {
              fs.mkdirSync(loopsDir, { recursive: true });
            }

            // Generate a session ID
            const sessionId = `cursor_${Date.now().toString(36)}`;
            const loopConfig = {
              session_id: sessionId,
              max_iterations: config.ralph.maxIterations || 10,
              current_iteration: 0,
              todo_path: path.join(
                vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ||
                  os.homedir(),
                "TODO.md",
              ),
              completion_criteria: config.ralph.criteria
                ? [config.ralph.criteria]
                : [],
              started_at: new Date().toISOString(),
            };

            // Write loop config
            const loopConfigPath = path.join(
              loopsDir,
              `session_${sessionId}.json`,
            );
            fs.writeFileSync(
              loopConfigPath,
              JSON.stringify(loopConfig, null, 2),
            );

            // Generate TODO.md from goals
            if (config.ralph.goals) {
              const todoPath = loopConfig.todo_path;
              const todoContent = `# TODO - Session ${sessionId}\n\n${config.ralph.goals
                .split("\n")
                .map((g: string) => g.trim())
                .filter((g: string) => g)
                .map((g: string) => `- [ ] ${g}`)
                .join("\n")}\n`;
              fs.writeFileSync(todoPath, todoContent);
              vscode.window.showInformationMessage(
                `Created TODO.md with ${config.ralph.goals.split("\n").filter((g: string) => g.trim()).length} tasks`,
              );
            }

            // Set up Cursor hooks if not already configured
            const hooksPath = path.join(
              vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ||
                os.homedir(),
              ".cursor",
              "hooks.json",
            );
            if (!fs.existsSync(hooksPath)) {
              const hooksDir = path.dirname(hooksPath);
              if (!fs.existsSync(hooksDir)) {
                fs.mkdirSync(hooksDir, { recursive: true });
              }
              const hooksConfig = {
                version: 1,
                hooks: {
                  stop: [
                    {
                      command: `python ${path.join(os.homedir(), ".config", "aa-workflow", "ralph_wiggum_hook.py")}`,
                    },
                  ],
                },
              };
              fs.writeFileSync(hooksPath, JSON.stringify(hooksConfig, null, 2));
              vscode.window.showInformationMessage(
                "Created .cursor/hooks.json for Ralph Wiggum loop",
              );
            }
          }

          vscode.window.showInformationMessage(
            "Session created! Open a new Cursor chat to start.",
          );
          ctx.dispatchAllUIUpdates();
        }
        break;

      case "saveTemplate":
        // Save the current configuration as a template
        if (message.config) {
          vscode.window.showInformationMessage(
            "Template saving - feature coming soon",
          );
        }
        break;

      case "importGemini": {
        // Import Gemini session
        const options: vscode.OpenDialogOptions = {
          canSelectMany: false,
          openLabel: "Import Gemini Session",
          filters: { "JSON files": ["json"] },
        };
        const fileUri = await vscode.window.showOpenDialog(options);
        if (fileUri && fileUri[0]) {
          vscode.window.showInformationMessage(
            `Importing Gemini session from ${fileUri[0].fsPath}`,
          );
          // TODO: Parse and import the session
        }
        break;
      }

      default:
        debugLog(`[CreateSession] Unknown action: ${action}`);
    }
  } catch (e) {
    console.error("[CreateSession] Error:", e);
    vscode.window.showErrorMessage(`Create session error: ${errorMessage(e)}`);
  }
}

// ============================================================================
// Performance Tracking Control Methods
// ============================================================================

export async function handlePerformanceAction(
  action: string,
  questionId?: string,
  category?: string,
  description?: string,
) {
  try {
    switch (action) {
      case "collectDaily": {
        // Run the daily collection skill
        vscode.window.showInformationMessage(
          "Starting daily performance collection...",
        );
        await vscode.commands.executeCommand(
          "composer.startComposerPrompt2",
          "agent",
        );
        await sleep(500);
        await vscode.commands.executeCommand("composer.focusComposer");
        await sleep(200);

        const collectCommand = `Run the daily performance collection skill:

skill_run("performance/collect_daily")

This will fetch today's work from Jira, GitLab, and local git repos, map to competencies, and save the daily data.`;

        await vscode.env.clipboard.writeText(collectCommand);
        await vscode.commands.executeCommand(
          "editor.action.clipboardPasteAction",
        );
        await sleep(200);
        await vscode.commands.executeCommand("composer.submitChat");
        break;
      }

      case "backfill": {
        // Run the backfill skill
        vscode.window.showInformationMessage(
          "Starting performance backfill...",
        );
        await vscode.commands.executeCommand(
          "composer.startComposerPrompt2",
          "agent",
        );
        await sleep(500);
        await vscode.commands.executeCommand("composer.focusComposer");
        await sleep(200);

        const backfillCommand = `Run the backfill skill to fill in missing days:

skill_run("performance/backfill_missing")

This will find any missing weekdays this quarter and collect data for them.`;

        await vscode.env.clipboard.writeText(backfillCommand);
        await vscode.commands.executeCommand(
          "editor.action.clipboardPasteAction",
        );
        await sleep(200);
        await vscode.commands.executeCommand("composer.submitChat");
        break;
      }

      case "evaluateAll":
      case "evaluate": {
        // Run the evaluation skill
        const evalTarget = questionId
          ? `question "${questionId}"`
          : "all questions";
        vscode.window.showInformationMessage(
          `Evaluating ${evalTarget} with AI...`,
        );
        await vscode.commands.executeCommand(
          "composer.startComposerPrompt2",
          "agent",
        );
        await sleep(500);
        await vscode.commands.executeCommand("composer.focusComposer");
        await sleep(200);

        const evalInput = questionId
          ? `'{"question_id": "${questionId}"}'`
          : "";
        const evalCommand = `Run the question evaluation skill:

skill_run("performance/evaluate_questions"${evalInput ? `, ${evalInput}` : ""})

This will use AI to generate summaries for ${evalTarget} based on collected evidence.`;

        await vscode.env.clipboard.writeText(evalCommand);
        await vscode.commands.executeCommand(
          "editor.action.clipboardPasteAction",
        );
        await sleep(200);
        await vscode.commands.executeCommand("composer.submitChat");
        break;
      }

      case "exportReport": {
        // Run the export skill
        vscode.window.showInformationMessage(
          "Generating performance report...",
        );
        await vscode.commands.executeCommand(
          "composer.startComposerPrompt2",
          "agent",
        );
        await sleep(500);
        await vscode.commands.executeCommand("composer.focusComposer");
        await sleep(200);

        const exportCommand = `Run the report export skill:

skill_run("performance/export_report")

This will generate a comprehensive quarterly report in markdown format.`;

        await vscode.env.clipboard.writeText(exportCommand);
        await vscode.commands.executeCommand(
          "editor.action.clipboardPasteAction",
        );
        await sleep(200);
        await vscode.commands.executeCommand("composer.submitChat");
        break;
      }

      case "logActivity":
        if (category && description) {
          // Log manual activity via MCP tool
          vscode.window.showInformationMessage(
            `Logging ${category} activity...`,
          );
          await vscode.commands.executeCommand(
            "composer.startComposerPrompt2",
            "agent",
          );
          await sleep(500);
          await vscode.commands.executeCommand("composer.focusComposer");
          await sleep(200);

          const logCommand = `Log this manual performance activity:

performance_log_activity("${category}", "${description.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}")

This will add the activity to today's performance data.`;

          await vscode.env.clipboard.writeText(logCommand);
          await vscode.commands.executeCommand(
            "editor.action.clipboardPasteAction",
          );
          await sleep(200);
          await vscode.commands.executeCommand("composer.submitChat");
        }
        break;

      case "addNote":
        if (questionId) {
          // Prompt for note text
          const noteText = await vscode.window.showInputBox({
            prompt: `Add a note for question: ${questionId}`,
            placeHolder: "Enter your note...",
          });

          if (noteText) {
            vscode.window.showInformationMessage(
              `Adding note to ${questionId}...`,
            );
            await vscode.commands.executeCommand(
              "composer.startComposerPrompt2",
              "agent",
            );
            await sleep(500);
            await vscode.commands.executeCommand("composer.focusComposer");
            await sleep(200);

            const noteCommand = `Add this note to the quarterly question:

performance_question_note("${questionId}", "${noteText.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}")

This will add the note as evidence for the question.`;

            await vscode.env.clipboard.writeText(noteCommand);
            await vscode.commands.executeCommand(
              "editor.action.clipboardPasteAction",
            );
            await sleep(200);
            await vscode.commands.executeCommand("composer.submitChat");
          }
        }
        break;

      case "viewSummary":
        if (questionId) {
          // Show the question summary in a new document
          vscode.window.showInformationMessage(
            `Loading summary for ${questionId}...`,
          );
          await vscode.commands.executeCommand(
            "composer.startComposerPrompt2",
            "agent",
          );
          await sleep(500);
          await vscode.commands.executeCommand("composer.focusComposer");
          await sleep(200);

          const viewCommand = `Show the summary for this quarterly question:

performance_questions("${questionId}")

Display the question text, evidence, notes, and AI-generated summary.`;

          await vscode.env.clipboard.writeText(viewCommand);
          await vscode.commands.executeCommand(
            "editor.action.clipboardPasteAction",
          );
          await sleep(200);
          await vscode.commands.executeCommand("composer.submitChat");
        }
        break;
    }

    // NOTE: performanceTabBadgeUpdate message removed - it was never handled in webview.
    // The PerformanceTab class handles its own badge updates via TabManager.
  } catch (e) {
    vscode.window.showErrorMessage(
      `Performance action failed: ${errorMessage(e)}`,
    );
  }
}

/**
 * Launch a new chat for a sprint issue.
 * @param issueKey Optional issue key - if not provided, prompts user
 * @param returnToCurrentChat If true, returns to the previously active chat after launching
 */

export async function testChatLauncher(
  issueKey?: string,
  returnToCurrentChat: boolean = false,
) {
  logger.log(
    "testChatLauncher() called, returnToCurrentChat: " + returnToCurrentChat,
  );

  try {
    // Import chat utilities
    const chatUtils = await import("./chatUtils");
    const { launchIssueChat, sendEnter, getActiveChatId, getComposerData } =
      chatUtils;

    // Debug: Show what we're getting from the database
    const composerData = getComposerData();
    const currentChatId = getActiveChatId();

    logger.log("Debug - composerData: " + (composerData ? "found" : "null"));
    logger.log("Debug - currentChatId: " + currentChatId);

    // If no issue key provided, prompt for one
    if (!issueKey) {
      const issueKeyPromise = vscode.window.showInputBox({
        prompt: "Enter a Jira issue key",
        placeHolder: "AAP-12345",
        value: "AAP-TEST-001",
      });

      // Auto-press Enter after a short delay to accept the default value
      setTimeout(() => {
        logger.log("Auto-pressing Enter for issue key input...");
        sendEnter();
      }, 250);

      issueKey = await issueKeyPromise;
    }

    if (!issueKey) {
      return;
    }

    // Launch the issue chat using the utility function
    // Format: "AAP-12345 short description" - Cursor keeps the issue key this way
    const chatId = await launchIssueChat(issueKey, {
      returnToPrevious: true, // Return to current chat after creating new one
      autoApprove: false,
      summary: "sprint work", // Short description that follows the issue key
    });

    if (chatId) {
      logger.log("Chat launched for " + issueKey + " chatId: " + chatId);

      // Wait a moment for Cursor to auto-name the chat, then verify
      logger.log("Waiting for Cursor to auto-name the chat...");
      await new Promise((resolve) => setTimeout(resolve, 2000));

      // Check what name Cursor gave the chat
      const updatedData = getComposerData();
      const newChat = updatedData?.allComposers?.find(
        (c: ComposerEntry) => c.composerId === chatId,
      );
      const chatName = newChat?.name || "Unknown";

      logger.log("========================================");
      logger.log("VERIFICATION RESULTS");
      logger.log("========================================");
      logger.log("Expected pattern: '" + issueKey + " sprint work'");
      logger.log("Actual chat name: '" + chatName + "'");

      const hasIssueKey = chatName.includes(issueKey);
      if (hasIssueKey) {
        logger.log("SUCCESS: Chat name contains issue key!");
        vscode.window.showInformationMessage(
          `✅ Chat created: "${chatName}" - Issue key preserved!`,
        );
      } else {
        logger.log("WARNING: Chat name does NOT contain issue key");
        vscode.window.showWarningMessage(
          `⚠️ Chat created but name is "${chatName}" - issue key was stripped`,
        );
      }
    } else {
      logger.log("Chat launched for " + issueKey + " (no chatId returned)");
      vscode.window.showWarningMessage(
        `Chat created for ${issueKey} but no ID returned`,
      );
    }
  } catch (e) {
    vscode.window.showErrorMessage(`Chat launcher failed: ${errorMessage(e)}`);
    logger.error("Chat launcher error", e);
  }
}

/**
 * Helper to sleep for a given number of milliseconds
 */

export async function viewMeetingNotes(
  ctx: ActionContext,
  sessionId: string,
): Promise<void> {
  // Find the session across all workspaces
  let session: ChatSession | null = null;
  if (ctx.workspaceState) {
    for (const ws of Object.values(ctx.workspaceState)) {
      if (ws.sessions && ws.sessions[sessionId]) {
        session = ws.sessions[sessionId];
        break;
      }
    }
  }

  if (
    !session ||
    !session.meeting_references ||
    session.meeting_references.length === 0
  ) {
    vscode.window.showInformationMessage(
      "No meeting notes found for this session.",
    );
    return;
  }

  // Build a quick pick list of meetings
  const items = session.meeting_references.map((ref: MeetingReference) => ({
    label: `📝 ${ref.title}`,
    description: ref.date,
    detail: `${ref.matches} mention${ref.matches > 1 ? "s" : ""} of session issues`,
    meetingId: ref.meeting_id,
  }));

  const selected = await vscode.window.showQuickPick(items, {
    placeHolder: `Select a meeting to view notes (${session.issue_key || "no issues"})`,
    title: "Meeting Notes",
  });

  if (selected) {
    // Open the meeting notes - for now, show info about how to access them
    // In the future, this could open a webview with the transcript
    const dbPath = path.join(
      os.homedir(),
      ".config",
      "aa-workflow",
      "meetings.db",
    );

    if (fs.existsSync(dbPath)) {
      // Query the transcript for this meeting
      try {
        const query = `SELECT speaker, text, timestamp FROM transcripts WHERE meeting_id = ${selected.meetingId} ORDER BY timestamp LIMIT 50`;
        // Use spawnSync to avoid shell/bashrc sourcing
        const sqlResult = spawnSync(
          resolveSqlite3Path(),
          ["-separator", "|||", dbPath, query],
          {
            encoding: "utf8",
            timeout: 5000,
          },
        );
        const result = sqlResult.stdout || "";

        if (result.trim()) {
          // Create a markdown preview of the transcript
          const lines = result.trim().split("\n");
          let markdown = `# ${selected.label.replace("📝 ", "")}\n\n**Date:** ${selected.description}\n\n## Transcript (first 50 entries)\n\n`;

          for (const line of lines) {
            const parts = line.split("|||");
            if (parts.length >= 3) {
              const [speaker, text, timestamp] = parts;
              const time = timestamp.split("T")[1]?.substring(0, 5) || "";
              markdown += `**${speaker}** (${time}): ${text}\n\n`;
            }
          }

          // Show in a new untitled document
          const doc = await vscode.workspace.openTextDocument({
            content: markdown,
            language: "markdown",
          });
          await vscode.window.showTextDocument(doc, { preview: true });
        } else {
          vscode.window.showInformationMessage(
            `No transcript found for meeting: ${selected.label}`,
          );
        }
      } catch (error) {
        vscode.window.showWarningMessage(
          `Failed to load transcript: ${errorMessage(error)}`,
        );
      }
    } else {
      vscode.window.showInformationMessage(
        `Meeting: ${selected.label}\nDate: ${selected.description}\n\nMeeting database not found at ${dbPath}`,
      );
    }
  }
}
