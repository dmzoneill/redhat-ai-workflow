/**
 * Data, filesystem, D-Bus, MCP, and session loaders for the Command Center panel.
 */

import * as fs from "fs";
import * as path from "path";
import * as os from "os";
import * as http from "http";
import * as vscode from "vscode";
import { spawnSync } from "child_process";
import type { PersonaCC as Persona } from "./data/types";
import { DBUS_SERVICES } from "./constants";
import { execAsync } from "./utils/index";
import { createLogger } from "./logger";
import {
  type ComposerEntry,
  type DBusQueryResult,
  type ExecError,
  type McpToolResponse,
  type ServiceStatus,
  type SessionSummary,
  type VectorProjectInfo,
  type WorkItem,
  errorMessage,
  parseDBusOutput,
  resolveSqlite3Path,
} from "./commandCenterTypes";

const logger = createLogger("CommandCenter");

function debugLog(msg: string): void {
  logger.log(msg);
}

export async function fetchOpenMRs(): Promise<WorkItem[]> {
  try {
    const { stdout } = await execAsync(
      `cd ~/src/redhat-ai-workflow && source .venv/bin/activate && python -c "
import asyncio
from tool_modules.aa_gitlab.src.tools_basic import _gitlab_mr_list_impl
result = asyncio.run(_gitlab_mr_list_impl('automation-analytics/automation-analytics-backend', 'opened', '', '', '', ''))
print(result[0].text if result else '[]')
" 2>/dev/null | head -50`,
      { timeout: 15000 },
    );
    // Parse the output - it's markdown table format
    const lines = stdout.trim().split("\n");
    const mrs: WorkItem[] = [];
    for (const line of lines) {
      const match = line.match(/^\|\s*!(\d+)\s*\|/);
      if (match) {
        mrs.push({ iid: match[1] });
      }
    }
    return mrs.slice(0, 5); // Return top 5
  } catch (e) {
    debugLog(`Failed to fetch open MRs: ${e}`);
    return [];
  }
}

/**
 * Fetch sprint issues from Jira via rh-issue CLI
 * Uses JQL: assignee = currentUser() AND sprint in openSprints()
 */

export async function fetchSprintIssues(): Promise<WorkItem[]> {
  try {
    // Use rh-issue CLI directly - it's more reliable than Python imports
    // The rh-issue script needs to run from its project directory
    const homeDir = process.env.HOME || os.homedir();
    const jiraCreatorDir = path.join(homeDir, "src", "jira-creator");
    const rhIssuePath = path.join(homeDir, "bin", "rh-issue");

    // Run with explicit working directory and required env vars
    // The rh-issue CLI needs JIRA_* environment variables
    // JIRA_AFFECTS_VERSION can be empty but the CLI requires it to be set to something
    const { stdout } = await execAsync(
      `/bin/bash -c 'source ~/.bashrc 2>/dev/null; export JIRA_AFFECTS_VERSION="\${JIRA_AFFECTS_VERSION:-N/A}"; cd "${jiraCreatorDir}" && ${rhIssuePath} search "assignee = currentUser() AND sprint in openSprints()" --max-results 20'`,
      { timeout: 30000 },
    );

    logger.log(
      `Jira search output (first 300 chars): ${stdout.substring(0, 300)}`,
    );

    // Parse the output - it's markdown table format
    // Format: Key | Issuetype | Status | Priority | Summary | Assignee | Reporter | Sprint | Story Points | Blocked
    const lines = stdout.trim().split("\n");
    const issues: WorkItem[] = [];
    for (const line of lines) {
      // Skip header and separator lines
      if (
        line.startsWith("Key") ||
        line.startsWith("-") ||
        line.startsWith("📊") ||
        line.trim() === ""
      ) {
        continue;
      }
      // Split by | and parse all columns
      const cols = line.split("|").map((c) => c.trim());
      if (cols.length >= 8 && cols[0].match(/^AAP-\d+$/)) {
        issues.push({
          key: cols[0],
          type: cols[1],
          status: cols[2],
          priority: cols[3],
          summary:
            cols[4].substring(0, 60) + (cols[4].length > 60 ? "..." : ""),
          assignee: cols[5] || "",
          reporter: cols[6] || "",
          sprint: cols[7] || "", // Capture sprint name
          storyPoints: Number.parseInt(cols[8]) || 0,
          blocked: cols[9] === "Yes" || cols[9] === "true",
        });
      }
    }

    logger.log(`Parsed ${issues.length} issues from Jira`);
    return issues;
  } catch (e) {
    logger.error("Failed to fetch sprint issues", e);
    // Log the actual error message
    if ((e as ExecError).stderr) {
      logger.error(`stderr: ${(e as ExecError).stderr}`);
    }
    if ((e as ExecError).stdout) {
      logger.log(`stdout was: ${(e as ExecError).stdout}`);
    }
    return [];
  }
}

/**
 * Refresh sprint issues via D-Bus and update the UI.
 *
 * ARCHITECTURE: Sprint state is loaded via D-Bus from the Sprint daemon.
 * The UI polls the daemon every 10 seconds for fresh data.
 */

export function loadVectorStats(): {
  projects: {
    project: string;
    indexed: boolean;
    files?: number;
    chunks?: number;
    diskSize?: string;
    indexAge?: string;
    isStale?: boolean;
    searches?: number;
    avgSearchMs?: number;
    watcherActive?: boolean;
  }[];
  totals: {
    indexedCount: number;
    totalChunks: number;
    totalFiles: number;
    totalSize: string;
    totalSearches: number;
    watchersActive: number;
  };
} {
  const result = {
    projects: [] as VectorProjectInfo[],
    totals: {
      indexedCount: 0,
      totalChunks: 0,
      totalFiles: 0,
      totalSize: "0 B",
      totalSearches: 0,
      watchersActive: 0,
    },
  };

  try {
    const vectorDir = path.join(
      os.homedir(),
      ".cache",
      "aa-workflow",
      "vectors",
    );
    if (!fs.existsSync(vectorDir)) {
      return result;
    }

    const projects = fs
      .readdirSync(vectorDir, { withFileTypes: true })
      .filter((entry) => entry.isDirectory())
      .map((entry) => entry.name);

    let totalSizeBytes = 0;

    for (const project of projects) {
      const metadataPath = path.join(vectorDir, project, "metadata.json");
      if (!fs.existsSync(metadataPath)) {
        result.projects.push({ project, indexed: false });
        continue;
      }

      try {
        const metadata = JSON.parse(fs.readFileSync(metadataPath, "utf-8"));

        // Calculate disk size
        let diskSizeBytes = 0;
        const projectDir = path.join(vectorDir, project);
        const stack: string[] = [projectDir];
        while (stack.length > 0) {
          const currentDir = stack.pop();
          if (!currentDir) {
            continue;
          }
          for (const entry of fs.readdirSync(currentDir, {
            withFileTypes: true,
          })) {
            const entryPath = `${currentDir}${path.sep}${entry.name}`;
            if (entry.isDirectory()) {
              stack.push(entryPath);
            } else {
              diskSizeBytes += fs.statSync(entryPath).size;
            }
          }
        }
        totalSizeBytes += diskSizeBytes;

        // Format disk size
        let diskSize = "0 B";
        if (diskSizeBytes >= 1024 * 1024) {
          diskSize = `${(diskSizeBytes / (1024 * 1024)).toFixed(1)} MB`;
        } else if (diskSizeBytes >= 1024) {
          diskSize = `${(diskSizeBytes / 1024).toFixed(1)} KB`;
        } else {
          diskSize = `${diskSizeBytes} B`;
        }

        // Calculate index age
        let indexAge = "Unknown";
        let isStale = false;
        const indexedAt = metadata.indexed_at;
        if (indexedAt) {
          const indexedTime = new Date(indexedAt);
          const now = new Date();
          const ageMs = now.getTime() - indexedTime.getTime();
          const ageMinutes = ageMs / (1000 * 60);
          const ageHours = ageMinutes / 60;
          const ageDays = ageHours / 24;

          if (ageDays >= 1) {
            indexAge = `${Math.floor(ageDays)}d ago`;
          } else if (ageHours >= 1) {
            indexAge = `${Math.floor(ageHours)}h ago`;
          } else if (ageMinutes >= 1) {
            indexAge = `${Math.floor(ageMinutes)}m ago`;
          } else {
            indexAge = "just now";
          }
          isStale = ageMinutes > 60;
        }

        // Get search stats
        const searchStats = metadata.search_stats || {};
        const chunks = metadata.stats?.chunks_created || 0;
        const files = Object.keys(metadata.file_hashes || {}).length;

        result.projects.push({
          project,
          indexed: true,
          files,
          chunks,
          diskSize,
          indexAge,
          isStale,
          searches: searchStats.total_searches || 0,
          avgSearchMs: searchStats.avg_search_time_ms || 0,
          watcherActive: false, // Can't easily check from extension
        });

        result.totals.indexedCount++;
        result.totals.totalChunks += chunks;
        result.totals.totalFiles += files;
        result.totals.totalSearches += searchStats.total_searches || 0;
      } catch {
        result.projects.push({ project, indexed: false });
      }
    }

    // Format total size
    if (totalSizeBytes >= 1024 * 1024) {
      result.totals.totalSize = `${(totalSizeBytes / (1024 * 1024)).toFixed(1)} MB`;
    } else if (totalSizeBytes >= 1024) {
      result.totals.totalSize = `${(totalSizeBytes / 1024).toFixed(1)} KB`;
    } else {
      result.totals.totalSize = `${totalSizeBytes} B`;
    }
  } catch (e) {
    console.error("Failed to load vector stats:", e);
  }

  return result;
}

// ============================================================================
// D-Bus / Services
// ============================================================================

export async function queryDBus(
  service: string,
  objectPath: string,
  iface: string,
  method: string,
  args?: { type: string; value: string }[],
): Promise<DBusQueryResult> {
  try {
    // Explicitly set DBUS_SESSION_BUS_ADDRESS in case Cursor doesn't inherit it
    const uid = process.getuid ? process.getuid() : 1000;
    const dbusAddr =
      process.env.DBUS_SESSION_BUS_ADDRESS || `unix:path=/run/user/${uid}/bus`;
    let cmd = `DBUS_SESSION_BUS_ADDRESS="${dbusAddr}" dbus-send --session --print-reply --dest=${service} ${objectPath} ${iface}.${method}`;

    // Add arguments if provided
    if (args && args.length > 0) {
      for (const arg of args) {
        // Escape double quotes and backslashes for shell
        const escapedValue = arg.value
          .replace(/\\/g, "\\\\") // Escape backslashes first
          .replace(/"/g, '\\"'); // Escape double quotes
        cmd += ` ${arg.type}:"${escapedValue}"`;
      }
    }

    debugLog(`D-Bus command: ${cmd}`);
    const { stdout } = await execAsync(cmd, { timeout: 30000 }); // 30s timeout for join operations

    // Parse D-Bus output
    const data = parseDBusOutput(stdout);
    return { success: true, data };
  } catch (e) {
    return { success: false, error: errorMessage(e) || "D-Bus query failed" };
  }
}

export async function checkServiceStatus(
  service: (typeof DBUS_SERVICES)[0],
): Promise<ServiceStatus> {
  try {
    const result = await queryDBus(
      service.service,
      service.path,
      service.interface,
      "GetStatus",
    );

    if (result.success) {
      return { running: true, status: result.data };
    }
    return { running: false, error: result.error };
  } catch {
    return { running: false, error: "Service not available" };
  }
}

export async function callMcpTool(
  toolName: string,
  args: Record<string, unknown>,
): Promise<McpToolResponse> {
  try {
    const response = await new Promise<McpToolResponse>((resolve, reject) => {
      const postData = JSON.stringify({ tool: toolName, args });
      const req = http.request(
        {
          hostname: "localhost",
          port: 8765,
          path: "/api/tool",
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "Content-Length": Buffer.byteLength(postData),
          },
        },
        (res) => {
          let data = "";
          res.on("data", (chunk) => (data += chunk));
          res.on("end", () => {
            try {
              resolve(JSON.parse(data));
            } catch {
              resolve({ result: data });
            }
          });
        },
      );
      req.on("error", reject);
      req.setTimeout(30000, () => {
        req.destroy();
        reject(new Error("Request timeout"));
      });
      req.write(postData);
      req.end();
    });
    return response;
  } catch (e) {
    debugLog(`[CreateSession] MCP tool call failed: ${errorMessage(e)}`);
    return { error: errorMessage(e) };
  }
}

/**
 * Load Cursor chat sessions from the workspace
 */

export function loadCursorSessions(): SessionSummary[] {
  const sessions: SessionSummary[] = [];

  try {
    // Get workspace URI
    const workspaceFolder = vscode.workspace.workspaceFolders?.[0];
    if (!workspaceFolder) return sessions;

    const workspaceUri = workspaceFolder.uri.toString();

    // Use the existing list_cursor_chats function pattern
    const workspaceStorageDir = path.join(
      os.homedir(),
      ".config",
      "Cursor",
      "User",
      "workspaceStorage",
    );

    if (!fs.existsSync(workspaceStorageDir)) return sessions;

    // Find matching workspace storage
    for (const storageDir of fs.readdirSync(workspaceStorageDir)) {
      const storagePath = path.join(workspaceStorageDir, storageDir);
      if (!fs.statSync(storagePath).isDirectory()) continue;

      const workspaceJson = path.join(storagePath, "workspace.json");
      if (!fs.existsSync(workspaceJson)) continue;

      try {
        const workspaceData = JSON.parse(
          fs.readFileSync(workspaceJson, "utf-8"),
        );
        const folderUri = workspaceData.folder || "";

        if (folderUri === workspaceUri) {
          const dbPath = path.join(storagePath, "state.vscdb");
          if (!fs.existsSync(dbPath)) continue;

          // Query the database
          const query =
            "SELECT value FROM ItemTable WHERE key = 'composer.composerData'";
          const sqlProc = spawnSync(resolveSqlite3Path(), [dbPath, query], {
            encoding: "utf-8",
            timeout: 5000,
          });
          const result = sqlProc.stdout || "";

          if (result.trim()) {
            const composerData = JSON.parse(result.trim()) as {
              allComposers?: ComposerEntry[];
            };
            const allComposers = composerData.allComposers || [];

            // Filter and sort chats
            const activeChats = allComposers
              .filter(
                (c) =>
                  !c.isArchived && !c.isDraft && (c.name || c.lastUpdatedAt),
              )
              .sort((a, b) => (b.lastUpdatedAt || 0) - (a.lastUpdatedAt || 0))
              .slice(0, 10);

            for (const chat of activeChats) {
              sessions.push({
                id: chat.composerId,
                name: chat.name || "Unnamed chat",
                lastUpdated: chat.lastUpdatedAt,
                source: "cursor",
                // These would need additional DB queries to populate
                issueKey: null,
                persona: null,
              });
            }
          }
          break; // Found matching workspace
        }
      } catch (e) {
        debugLog(`[CreateSession] Error parsing workspace.json: ${e}`);
      }
    }
  } catch (e) {
    debugLog(
      `[CreateSession] Error loading Cursor sessions: ${errorMessage(e)}`,
    );
  }

  return sessions;
}

/**
 * Load Claude Console sessions from ~/.claude/
 */

export function loadClaudeSessions(): SessionSummary[] {
  const sessions: SessionSummary[] = [];
  const claudeDir = path.join(os.homedir(), ".claude");
  const claudeConfigDir = path.join(os.homedir(), ".config", "claude-code");

  for (const baseDir of [claudeDir, claudeConfigDir]) {
    if (!fs.existsSync(baseDir)) continue;

    const projectsDir = path.join(baseDir, "projects");
    if (fs.existsSync(projectsDir)) {
      try {
        const projects = fs.readdirSync(projectsDir, { withFileTypes: true });
        for (const project of projects) {
          if (project.isDirectory()) {
            const projectPath = path.join(projectsDir, project.name);
            const sessionFiles = fs
              .readdirSync(projectPath)
              .filter((f) => f.endsWith(".jsonl"));
            for (const sessionFile of sessionFiles.slice(0, 5)) {
              // Limit per project
              sessions.push({
                id: sessionFile.replace(".jsonl", ""),
                name: project.name,
                path: path.join(projectPath, sessionFile),
                source: "claude",
              });
            }
          }
        }
      } catch (e) {
        debugLog(`[CreateSession] Error reading Claude sessions: ${e}`);
      }
    }
  }

  return sessions.slice(0, 10); // Limit total
}

/**
 * Load Gemini sessions from import directory
 */

export function loadGeminiSessions(): SessionSummary[] {
  const sessions: SessionSummary[] = [];
  const geminiDir = path.join(
    os.homedir(),
    ".config",
    "aa-workflow",
    "gemini_sessions",
  );

  if (fs.existsSync(geminiDir)) {
    try {
      const files = fs
        .readdirSync(geminiDir)
        .filter((f) => f.endsWith(".json"));
      for (const file of files.slice(0, 10)) {
        sessions.push({
          id: file.replace(".json", ""),
          name: file.replace(".json", ""),
          path: path.join(geminiDir, file),
          source: "gemini",
        });
      }
    } catch (e) {
      debugLog(`[CreateSession] Error reading Gemini sessions: ${e}`);
    }
  }

  return sessions;
}

export function getSkillsForPersona(
  personaName: string,
  personas: Persona[],
): string[] {
  const persona = personas.find(
    (p) => p.name === personaName || p.fileName === personaName,
  );
  return persona?.skills || [];
}

/**
 * Get tool count for a specific persona by calculating from its tool modules.
 * This is used as a fallback when session.tool_count is not available.
 */

export function getToolCountForPersona(
  personaName: string,
  personas: Persona[],
): number {
  const persona = personas.find(
    (p) => p.name === personaName || p.fileName === personaName,
  );
  // Use cached toolCount from persona if available
  if (persona?.toolCount) {
    return persona.toolCount;
  }
  // Otherwise calculate from tool modules
  if (persona?.tools) {
    return persona.tools.reduce((sum: number, moduleName: string) => {
      return sum + countToolsInModule(moduleName);
    }, 0);
  }
  return 0;
}

/**
 * Count actual tools in a tool module by scanning for @tool decorators.
 */

export function countToolsInModule(moduleName: string): number {
  const workspaceRoot =
    vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ||
    path.join(os.homedir(), "src", "redhat-ai-workflow");

  // Handle _basic and _extra suffixes
  const baseName = moduleName.replace("_basic", "").replace("_extra", "");
  const moduleDir = path.join(
    workspaceRoot,
    "tool_modules",
    `aa_${baseName}`,
    "src",
  );

  if (!fs.existsSync(moduleDir)) {
    return 0;
  }

  // Determine which file to check
  let filesToCheck: string[];
  if (moduleName.endsWith("_basic")) {
    filesToCheck = ["tools_basic.py"];
  } else if (moduleName.endsWith("_extra")) {
    filesToCheck = ["tools_extra.py"];
  } else {
    filesToCheck = ["tools_basic.py", "tools.py"];
  }

  for (const filename of filesToCheck) {
    const toolsFile = path.join(moduleDir, filename);
    if (fs.existsSync(toolsFile)) {
      try {
        const content = fs.readFileSync(toolsFile, "utf-8");
        // Count @server.tool, @registry.tool, or @mcp.tool decorators
        const matches = content.match(/@(?:server|registry|mcp)\.tool\s*\(/g);
        return matches ? matches.length : 0;
      } catch {
        // Ignore read errors
      }
    }
  }
  return 0;
}

/**
 * Load personas via D-Bus from ConfigDaemon.
 * Falls back to file-based loading if D-Bus fails.
 */
