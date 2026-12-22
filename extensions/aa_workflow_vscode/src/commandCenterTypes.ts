/**
 * Shared types, trusted executable path resolvers, and pure formatting helpers
 * for the Command Center panel.
 */

import * as fs from "fs";
import * as path from "path";
import type {
  PersonaCC as Persona,
  WorkspaceExportedState,
} from "./data/types";
import type { SprintState } from "./sprintRenderer";

const PYTHON3_CANDIDATES = [
  "/usr/bin/python3",
  "/usr/local/bin/python3",
  "/bin/python3",
] as const;

const SQLITE3_CANDIDATES = [
  "/usr/bin/sqlite3",
  "/usr/local/bin/sqlite3",
  "/bin/sqlite3",
] as const;

/**
 * Resolve an absolute python3 path, preferring the project's venv/uv interpreter
 * ($VIRTUAL_ENV/bin/python3, then <projectRoot>/.venv/bin/python3) before trusted
 * system locations. Only absolute paths are returned, so PATH is never searched (S4036).
 */
export function resolvePython3Path(
  projectRoot?: string,
  env: NodeJS.ProcessEnv = process.env,
  existsFn: (filePath: string) => boolean = fs.existsSync,
): string {
  const venvCandidates: string[] = [];
  if (env.VIRTUAL_ENV && path.isAbsolute(env.VIRTUAL_ENV)) {
    venvCandidates.push(
      `${path.normalize(env.VIRTUAL_ENV)}${path.sep}bin${path.sep}python3`,
    );
  }
  if (projectRoot && path.isAbsolute(projectRoot)) {
    venvCandidates.push(
      `${path.normalize(projectRoot)}${path.sep}.venv${path.sep}bin${path.sep}python3`,
    );
  }
  for (const candidate of [...venvCandidates, ...PYTHON3_CANDIDATES]) {
    if (existsFn(candidate)) {
      return candidate;
    }
  }
  return PYTHON3_CANDIDATES[0];
}

/**
 * Resolve an absolute path to the sqlite3 binary without searching PATH (S4036).
 */
export function resolveSqlite3Path(
  existsFn: (filePath: string) => boolean = fs.existsSync,
): string {
  for (const candidate of SQLITE3_CANDIDATES) {
    if (existsFn(candidate)) {
      return candidate;
    }
  }
  return SQLITE3_CANDIDATES[0];
}

export interface ComposerEntry {
  composerId?: string;
  name?: string;
  isArchived?: boolean;
  isDraft?: boolean;
  lastUpdatedAt?: number;
}

/** A chat/session row shown in the Create Session tab. */
export interface SessionSummary {
  id?: string;
  name: string;
  lastUpdated?: number | string;
  source: string;
  issueKey?: string | null;
  persona?: string | null;
  [field: string]: unknown;
}

/** Status of a background daemon or the MCP server. */
export interface ServiceStatus {
  running: boolean;
  status?: unknown;
  error?: string;
  pid?: number;
}

/** Availability of one Ollama inference instance. */
export interface OllamaStatus {
  available: boolean;
  port: number;
}

/** A Jira issue or GitLab MR summary. */
export interface WorkItem {
  key?: string;
  id?: string | number;
  iid?: string;
  title?: string;
  summary?: string;
  status?: string;
  repo?: string;
  type?: string;
  priority?: string;
  assignee?: string;
  reporter?: string;
  sprint?: string;
  storyPoints?: number;
  blocked?: boolean;
  [field: string]: unknown;
}

/** Current work snapshot shown on the overview tab. */
export interface CurrentWorkSnapshot {
  activeIssue: WorkItem | null;
  activeMR: WorkItem | null;
  followUps: WorkItem[];
  sprintIssues: WorkItem[];
  activeRepo: string | null;
  totalActiveIssues: number;
  totalActiveMRs: number;
  allActiveIssues: {
    key: string;
    summary: string;
    project: string;
    workspace: string;
  }[];
  allActiveMRs: {
    id: string;
    title: string;
    project: string;
    workspace: string;
  }[];
}

/** Raw result of a dbus-send call. */
export interface DBusQueryResult {
  success: boolean;
  data?: unknown;
  error?: string;
}

/** Sprint bot state as returned by BotSprint get_state. */
export interface SprintDBusState {
  issues?: SprintState["issues"];
  currentSprint?: SprintState["currentSprint"];
  nextSprint?: SprintState["nextSprint"];
  automaticMode?: boolean;
  manuallyStarted?: boolean;
  backgroundTasks?: boolean;
  processingIssue?: string | null;
  lastUpdated?: string;
}

/** Message payload from the Create Session tab. */
export interface CreateSessionMessage {
  issueKey?: string;
  personaId?: string;
  query?: string;
  sessionId?: string;
  config?: {
    ralph?: {
      enabled?: boolean;
      maxIterations?: number;
      criteria?: string;
      goals?: string;
    };
    [field: string]: unknown;
  };
}

/** A meeting note, transcript entry or bot log entry from the Meet daemon. */
export interface MeetingNoteData {
  title?: string;
  date?: string;
  duration?: number;
  participants?: string[];
  summary?: string;
  actionItems?: string[];
  keyPoints?: string[];
  [field: string]: unknown;
}

export interface MeetLogEntry {
  timestamp?: string | number;
  speaker?: string;
  level?: string;
  message?: string;
  text?: string;
}

/** The Skills tab state read when deciding whether to skip a re-render. */
export interface SkillsTabView {
  isMindMapActive?: () => boolean;
  skillView?: string;
  detailedExecution?: { status?: string } | null;
}

/**
 * Session daemon state. The daemon sends WorkspaceState-shaped workspaces
 * (data/types), not the WorkspaceInfo declared on the D-Bus client.
 */
export interface SessionStatePayload {
  workspaces?: WorkspaceExportedState;
  workspace_count?: number;
}

/** Response body from the MCP HTTP tool endpoint. */
export interface McpToolResponse {
  error?: string;
  result?: unknown;
  messages?: unknown[];
  results?: unknown[];
  [field: string]: unknown;
}

/** Per-project vector index info. */
export interface VectorProjectInfo {
  project: string;
  indexed: boolean;
  [field: string]: unknown;
}

/** A session search hit. */
export interface SessionSearchResult {
  [field: string]: unknown;
}

/** Error thrown by child_process exec helpers. */
export interface ExecError {
  stderr?: string;
  stdout?: string;
}

/** Message text for any thrown value. */
export function errorMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function parseDBusOutput(output: string): unknown {
  try {
    // Look for JSON object in the output
    const jsonObjMatch = output.match(/string\s+"(\{[\s\S]*\})"/);
    if (jsonObjMatch) {
      return JSON.parse(jsonObjMatch[1]);
    }

    // Look for JSON array in the output
    const jsonArrMatch = output.match(/string\s+"(\[[\s\S]*\])"/);
    if (jsonArrMatch) {
      return JSON.parse(jsonArrMatch[1]);
    }

    // Parse simple values
    const lines = output.split("\n").filter((l) => l.trim());
    for (const line of lines) {
      const stringMatch = line.match(/string\s+"([^"]*)"/);
      if (stringMatch) {
        return stringMatch[1];
      }
      const intMatch = line.match(/int32\s+(\d+)/);
      if (intMatch) {
        return Number.parseInt(intMatch[1], 10);
      }
      const boolMatch = line.match(/boolean\s+(true|false)/);
      if (boolMatch) {
        return boolMatch[1] === "true";
      }
    }

    return output;
  } catch {
    return output;
  }
}

export function formatMeetingNote(note: MeetingNoteData): string {
  const lines = [
    `# ${note.title || "Meeting Notes"}`,
    "",
    `**Date:** ${note.date || "Unknown"}`,
    `**Duration:** ${note.duration || 0} minutes`,
    `**Participants:** ${note.participants?.join(", ") || "Unknown"}`,
    "",
    "## Summary",
    note.summary || "_No summary available_",
    "",
    "## Action Items",
    ...(note.actionItems?.map((item: string) => `- [ ] ${item}`) || [
      "_No action items_",
    ]),
    "",
    "## Key Points",
    ...(note.keyPoints?.map((point: string) => `- ${point}`) || [
      "_No key points_",
    ]),
    "",
  ];
  return lines.join("\n");
}

export function formatTranscript(
  transcript: MeetLogEntry[] | { entries?: MeetLogEntry[] },
): string {
  const entries = Array.isArray(transcript)
    ? transcript
    : transcript.entries || [];
  const lines = [
    "# Meeting Transcript",
    "",
    `_${entries.length} entries_`,
    "",
    "---",
    "",
  ];

  for (const entry of entries) {
    const time = entry.timestamp
      ? new Date(entry.timestamp).toLocaleTimeString()
      : "";
    lines.push(`**${entry.speaker || "Unknown"}** ${time ? `(${time})` : ""}`);
    lines.push(entry.text || "");
    lines.push("");
  }

  return lines.join("\n");
}

export function formatBotLog(
  log: MeetLogEntry[] | { entries?: MeetLogEntry[] },
): string {
  const entries = Array.isArray(log) ? log : log.entries || [];
  const lines = ["=== Meeting Bot Log ===", ""];

  for (const entry of entries) {
    const time = entry.timestamp ? new Date(entry.timestamp).toISOString() : "";
    const level = entry.level || "INFO";
    lines.push(`[${time}] [${level}] ${entry.message || entry.text || ""}`);
  }

  return lines.join("\n");
}

// ============================================================================
// Config File Management
// ============================================================================

export function formatModuleName(name: string): string {
  const nameMap: Record<string, string> = {
    workflow: "Core Workflow",
    git: "Git",
    gitlab: "GitLab",
    jira: "Jira",
    k8s: "Kubernetes",
    bonfire: "Bonfire",
    quay: "Quay",
    konflux: "Konflux",
    prometheus: "Prometheus",
    alertmanager: "Alertmanager",
    kibana: "Kibana",
    slack: "Slack",
    google_calendar: "Google Calendar",
    concur: "SAP Concur",
    lint: "Linting",
    appinterface: "App Interface",
    dev_workflow: "Dev Workflow",
  };
  return (
    nameMap[name] ||
    name
      .split("_")
      .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
      .join(" ")
  );
}

export function getModuleDescription(name: string): string {
  const descMap: Record<string, string> = {
    workflow: "Core tools: memory, sessions, skills, agents • All personas",
    git: "Git operations: commits, branches, diffs • 👨‍💻 📦",
    gitlab: "GitLab: MRs, CI/CD, pipelines • 👨‍💻",
    jira: "Jira: issues, sprints, comments • All personas",
    k8s: "Kubernetes: pods, deployments, logs • 🔧 🚨",
    bonfire: "Bonfire: ephemeral environments • 🔧",
    quay: "Quay: container images, tags • 🔧 📦",
    konflux: "Konflux: builds, pipelines • 📦",
    prometheus: "Prometheus: metrics, alerts • 🚨",
    alertmanager: "Alertmanager: alert management • 🚨",
    kibana: "Kibana: log search, dashboards • 🚨",
    slack: "Slack: messages, channels • 📊",
    google_calendar: "Google Calendar: events, meetings • 📊",
    concur: "SAP Concur: expense management • 📊",
    lint: "Code linting: flake8, black, ruff • 👨‍💻",
    appinterface: "App Interface: SaaS deployments • 📦",
    dev_workflow: "Development workflow helpers • 👨‍💻",
  };
  return descMap[name] || `Tools for ${name}`;
}

export function getModuleIcon(name: string): string {
  const iconMap: Record<string, string> = {
    workflow: "⚡",
    git: "📦",
    gitlab: "🦊",
    jira: "🎫",
    k8s: "☸️",
    bonfire: "🔥",
    quay: "🐳",
    konflux: "🔄",
    prometheus: "📊",
    alertmanager: "🚨",
    kibana: "📋",
    slack: "💬",
    google_calendar: "📅",
    concur: "💰",
    lint: "🔍",
    appinterface: "🔌",
    dev_workflow: "🛠️",
  };
  return iconMap[name] || "🔧";
}

/**
 * Get cached personas, triggering async load if not cached.
 */

export function sortPersonas(personas: Persona[]): Persona[] {
  return personas.sort((a, b) => {
    if (a.isInternal !== b.isInternal) return a.isInternal ? 1 : -1;
    if (a.isAgent !== b.isAgent) return a.isAgent ? 1 : -1;
    if (a.isSlim !== b.isSlim) return a.isSlim ? 1 : -1;
    return a.name.localeCompare(b.name);
  });
}

/**
 * Returns cached personas (synchronous access).
 * Call loadPersonasAsync() to refresh the cache.
 */

export function getPersonaIcon(name: string): string {
  const iconMap: Record<string, string> = {
    developer: "👨‍💻",
    devops: "🔧",
    incident: "🚨",
    release: "📦",
    admin: "📊",
    slack: "💬",
    core: "⚙️",
    universal: "🌐",
    researcher: "🔍",
    meetings: "📅",
    observability: "📈",
    project: "📁",
    workspace: "🏠",
    code: "💻",
  };
  return iconMap[name] || "🤖";
}

export function getPersonaColor(name: string): string {
  const colorMap: Record<string, string> = {
    developer: "purple",
    devops: "cyan",
    incident: "pink",
    release: "green",
    admin: "orange",
    slack: "blue",
    core: "gray",
    universal: "gray",
    researcher: "yellow",
    meetings: "teal",
    observability: "indigo",
    project: "amber",
    workspace: "slate",
    code: "violet",
  };
  return colorMap[name] || "purple";
}

export function formatRelativeTime(isoString: string): string {
  try {
    const date = new Date(isoString);
    const now = new Date();
    const diffMs = now.getTime() - date.getTime();
    const diffMins = Math.floor(diffMs / 60000);
    const diffHours = Math.floor(diffMs / 3600000);
    const diffDays = Math.floor(diffMs / 86400000);

    if (diffMins < 1) return "Just now";
    if (diffMins < 60) return `${diffMins}m ago`;
    if (diffHours < 24) return `${diffHours}h ago`;
    if (diffDays < 7) return `${diffDays}d ago`;
    return date.toLocaleDateString();
  } catch {
    return "Unknown";
  }
}

// ============================================================================
// Workspace State Methods
// ============================================================================

/**
 * Load all daemon state via D-Bus.
 *
 * ARCHITECTURE: UI communicates with daemons ONLY via D-Bus.
 * - All reads go through D-Bus get_state methods
 * - All writes go through D-Bus action methods
 * - State files are internal to daemons (UI never reads/writes them)
 *
 * This prevents race conditions and ensures daemons own their state.
 */

export function getGroupIcon(groupName: string): string {
  // Icons for personas
  const personaIcons: Record<string, string> = {
    developer: "👨‍💻",
    devops: "🔧",
    incident: "🚨",
    release: "🚀",
  };

  if (personaIcons[groupName.toLowerCase()]) {
    return personaIcons[groupName.toLowerCase()];
  }

  // Icons for projects (or default)
  if (groupName === "No Project") return "📁";
  return "📦";
}

export function getGroupColor(groupName: string): string {
  // Colors for personas
  const personaColors: Record<string, string> = {
    developer: "cyan",
    devops: "green",
    incident: "red",
    release: "purple",
  };

  if (personaColors[groupName.toLowerCase()]) {
    return personaColors[groupName.toLowerCase()];
  }

  // Default color for projects
  if (groupName === "No Project") return "gray";
  return "blue";
}

export function formatNumber(num: number): string {
  if (num >= 1000000) return `${(num / 1000000).toFixed(1)}M`;
  if (num >= 1000) return `${(num / 1000).toFixed(1)}K`;
  return num.toString();
}

/**
 * Generate HTML using the modular HtmlGenerator approach.
 * This is a simplified alternative to _getHtmlForWebview that uses
 * external CSS/JS files and tab classes for content generation.
 */

export function formatTime(timestamp: string | undefined): string {
  if (!timestamp) return "Unknown";
  try {
    const date = new Date(timestamp);
    return date.toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "Unknown";
  }
}

export function getSkillIcon(skillName: string): string {
  // Map skill names to appropriate icons
  const iconMap: Record<string, string> = {
    // Daily routines
    coffee: "☕",
    beer: "🍺",
    standup: "📋",

    // Git/PR workflows
    start_work: "🚀",
    create_mr: "📝",
    check_my_prs: "🔀",
    check_mr_feedback: "💬",
    close_mr: "✅",
    close_issue: "✔️",

    // CI/CD
    check_ci_health: "🔧",
    ci_retry: "🔄",
    cancel_pipeline: "⏹️",
    check_integration_tests: "🧪",

    // Deployment
    deploy_ephemeral: "🚀",
    test_mr_ephemeral: "🧪",
    release_namespace: "🗑️",

    // Jira
    create_jira_issue: "📋",
    clone_jira_issue: "📑",

    // Monitoring/Alerts
    investigate_alert: "🔍",
    check_alerts: "🚨",

    // Cleanup/Maintenance
    cleanup_branches: "🧹",
    check_secrets: "🔐",

    // Knowledge/Memory
    bootstrap_knowledge: "📚",
    add_project: "➕",

    // App Interface
    appinterface_check: "🔌",
  };

  // Check for exact match
  if (iconMap[skillName]) {
    return iconMap[skillName];
  }

  // Check for partial matches
  const name = skillName.toLowerCase();
  if (name.includes("deploy") || name.includes("release")) return "🚀";
  if (name.includes("test") || name.includes("check")) return "🧪";
  if (name.includes("mr") || name.includes("pr")) return "🔀";
  if (name.includes("jira") || name.includes("issue")) return "📋";
  if (name.includes("alert") || name.includes("incident")) return "🚨";
  if (name.includes("cleanup") || name.includes("clean")) return "🧹";
  if (name.includes("ci") || name.includes("pipeline")) return "🔧";
  if (name.includes("git") || name.includes("branch")) return "🌿";
  if (name.includes("secret") || name.includes("auth")) return "🔐";
  if (name.includes("knowledge") || name.includes("learn")) return "📚";

  // Default icon
  return "⚡";
}
