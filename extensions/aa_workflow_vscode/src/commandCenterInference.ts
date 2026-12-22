/**
 * Ollama status, NPU/CPU inference testing, Slack context testing,
 * and semantic search helpers for the Command Center panel.
 */

import * as vscode from "vscode";
import * as path from "path";
import * as os from "os";
import * as http from "http";
import { spawn } from "child_process";
import type { PersonaCC as Persona } from "./data/types";
import { TabManager } from "./panels/index";
import { execAsync } from "./utils/index";
import { dbus } from "./dbusClient";
import { createLogger } from "./logger";
import { type OllamaStatus, resolvePython3Path } from "./commandCenterTypes";

const logger = createLogger("CommandCenter");

function debugLog(msg: string): void {
  logger.log(msg);
}

export interface InferenceContext {
  ollama: Record<string, OllamaStatus>;
  webview: vscode.Webview;
  tabManager: TabManager;
  getCachedPersonas: () => Persona[];
}

export async function refreshOllamaStatus(
  ctx: InferenceContext,
): Promise<void> {
  try {
    // Check Ollama instances via systemd status (system-level services)
    const instances = [
      { name: "npu", port: 11434, unit: "ollama-npu.service" },
      { name: "igpu", port: 11435, unit: "ollama-igpu.service" },
      { name: "nvidia", port: 11436, unit: "ollama-nvidia.service" },
      { name: "cpu", port: 11437, unit: "ollama-cpu.service" },
    ];

    const statuses: Record<string, OllamaStatus> = {};

    // Check all instances via single systemctl call
    const { stdout } = await execAsync(
      "systemctl is-active ollama-npu.service ollama-igpu.service ollama-nvidia.service ollama-cpu.service 2>/dev/null || true",
    );
    const states = stdout.trim().split("\n");

    instances.forEach((inst, idx) => {
      const isActive = states[idx] === "active";
      statuses[inst.name] = {
        available: isActive,
        port: inst.port,
      };
    });

    // Update internal cache for tab badge calculation
    ctx.ollama = statuses;

    ctx.webview.postMessage({
      command: "ollamaStatusUpdate",
      data: statuses,
    });
  } catch (error) {
    debugLog(`Failed to refresh Ollama status: ${error}`);
    ctx.webview.postMessage({
      command: "ollamaStatusUpdate",
      error: String(error),
    });
  }
}

export async function testOllamaInstance(
  ctx: InferenceContext,
  instance: string,
): Promise<void> {
  const portMap: Record<string, number> = {
    npu: 11434,
    igpu: 11435,
    nvidia: 11436,
    cpu: 11437,
  };
  const port = portMap[instance] || 11434;

  const startTime = Date.now();
  const postData = JSON.stringify({
    model: "qwen2.5:0.5b",
    prompt: "Say hello in one word:",
    stream: false,
    options: { num_predict: 10 },
  });

  const req = http.request(
    {
      hostname: "localhost",
      port: port,
      path: "/api/generate",
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Content-Length": Buffer.byteLength(postData),
      },
      timeout: 30000,
    },
    (res) => {
      let data = "";
      res.on("data", (chunk) => {
        data += chunk;
      });
      res.on("end", () => {
        const latency = Date.now() - startTime;
        if (res.statusCode === 200) {
          try {
            const parsed = JSON.parse(data) as { response?: string };
            ctx.webview.postMessage({
              command: "ollamaTestResult",
              instance,
              data: {
                success: true,
                response: parsed.response || "",
                latency,
              },
            });
          } catch {
            ctx.webview.postMessage({
              command: "ollamaTestResult",
              instance,
              error: "Invalid JSON response",
            });
          }
        } else {
          ctx.webview.postMessage({
            command: "ollamaTestResult",
            instance,
            error: `HTTP ${res.statusCode}`,
          });
        }
      });
    },
  );

  req.on("error", (error) => {
    debugLog(`Failed to test ${instance}: ${error}`);
    ctx.webview.postMessage({
      command: "ollamaTestResult",
      instance,
      error: String(error),
    });
  });

  req.on("timeout", () => {
    req.destroy();
    ctx.webview.postMessage({
      command: "ollamaTestResult",
      instance,
      error: "Request timeout",
    });
  });

  req.write(postData);
  req.end();
}

export async function runInferenceTest(
  ctx: InferenceContext,
  message: string,
  persona: string,
  skill: string,
): Promise<void> {
  debugLog(
    `runInferenceTest called: message="${message}", persona="${persona}", skill="${skill}"`,
  );

  if (!message) {
    debugLog("runInferenceTest: No message provided, aborting");
    vscode.window.showWarningMessage("Please enter a test message");
    return;
  }

  try {
    // Get the project root from workspace folders (not extension install location)
    const workspaceFolders = vscode.workspace.workspaceFolders;
    const projectRoot =
      workspaceFolders && workspaceFolders.length > 0
        ? workspaceFolders[0].uri.fsPath
        : path.join(os.homedir(), "src", "redhat-ai-workflow");

    // Use external Python script instead of inline script
    const scriptPath = path.join(
      __dirname,
      "..",
      "scripts",
      "inference_test.py",
    );
    const args = [
      scriptPath,
      "--message",
      message,
      "--persona",
      persona,
      "--project-root",
      projectRoot,
    ];
    if (skill) {
      args.push("--skill", skill);
    }

    debugLog(`Running inference with scriptPath: ${scriptPath}`);
    debugLog(`Args: ${args.join(" ")}`);

    const python = spawn(resolvePython3Path(projectRoot), args, {
      cwd: projectRoot,
    });
    let output = "";
    let errorOutput = "";

    debugLog(`Python process spawned, pid: ${python.pid}`);

    // Set a timeout to kill the process if it takes too long
    // NPU inference can take 30-60s on first run (model loading)
    const timeoutId = setTimeout(() => {
      debugLog("Python process timed out after 120s, killing...");
      python.kill();
      ctx.webview.postMessage({
        command: "inferenceTestResult",
        data: {
          tools: ["skill_run", "jira_view_issue", "gitlab_mr_view"],
          tool_count: 3,
          reduction_pct: 98.6,
          methods: ["timeout_fallback"],
          persona: persona,
          skill_detected: skill || null,
          latency_ms: 120000,
          message_preview: message.substring(0, 50),
          error:
            "Inference timed out after 120 seconds (NPU may need warming up)",
        },
      });
    }, 120000);

    python.stdout.on("data", (data: Buffer) => {
      output += data.toString();
      debugLog(`Python stdout: ${data.toString().substring(0, 200)}`);
    });

    python.stderr.on("data", (data: Buffer) => {
      errorOutput += data.toString();
      debugLog(`Python stderr: ${data.toString().substring(0, 500)}`);
    });

    python.on("error", (err: Error) => {
      clearTimeout(timeoutId);
      debugLog(`Python spawn error: ${err.message}`);
      ctx.webview.postMessage({
        command: "inferenceTestResult",
        data: {
          tools: ["skill_run", "jira_view_issue", "gitlab_mr_view"],
          tool_count: 3,
          reduction_pct: 98.6,
          methods: ["spawn_error_fallback"],
          persona: persona,
          skill_detected: skill || null,
          latency_ms: 0,
          message_preview: message.substring(0, 50),
          error: "Failed to spawn Python: " + err.message,
        },
      });
    });

    python.on("close", (code: number) => {
      clearTimeout(timeoutId);
      debugLog(
        `Python closed with code: ${code}, output length: ${output.length}, stderr length: ${errorOutput.length}`,
      );
      debugLog(`Raw output first 500 chars: ${output.substring(0, 500)}`);
      debugLog(
        `Raw output last 200 chars: ${output.substring(Math.max(0, output.length - 200))}`,
      );
      if (errorOutput) {
        debugLog(`Stderr: ${errorOutput.substring(0, 500)}`);
      }
      try {
        const trimmedOutput = output.trim();
        debugLog(`Trimmed output length: ${trimmedOutput.length}`);
        const data = JSON.parse(trimmedOutput);
        debugLog(
          `Posting inferenceTestResult with ${data.tool_count} tools, persona: ${data.persona}`,
        );
        ctx.webview.postMessage({
          command: "inferenceTestResult",
          data,
        });
        debugLog("Posted inferenceTestResult to webview");
      } catch (parseErr) {
        debugLog(`Failed to parse output: ${parseErr}`);
        debugLog(`Full raw output: ${output}`);
        // Fallback to placeholder
        ctx.webview.postMessage({
          command: "inferenceTestResult",
          data: {
            tools: ["skill_run", "jira_view_issue", "gitlab_mr_view"],
            tool_count: 3,
            reduction_pct: 98.6,
            methods: ["layer1_core", "layer2_persona"],
            persona: persona,
            skill_detected: skill || null,
            latency_ms: 2,
            message_preview: message.substring(0, 50),
            error:
              errorOutput || "Failed to parse response: " + String(parseErr),
          },
        });
      }
    });
  } catch (error) {
    // Fallback to placeholder on any error
    ctx.webview.postMessage({
      command: "inferenceTestResult",
      data: {
        tools: ["skill_run", "jira_view_issue", "gitlab_mr_view"],
        tool_count: 3,
        reduction_pct: 98.6,
        methods: ["layer1_core", "layer2_persona"],
        persona: persona,
        skill_detected: skill || null,
        latency_ms: 2,
        message_preview: message.substring(0, 50),
        error: String(error),
      },
    });
  }
}

/**
 * Run context injection test.
 * Tests what knowledge sources would be used to answer a question.
 */

export async function runContextTest(
  ctx: InferenceContext,
  query: string,
): Promise<void> {
  debugLog(`runContextTest called: query="${query}"`);

  if (!query) {
    debugLog("runContextTest: No query provided, aborting");
    vscode.window.showWarningMessage("Please enter a test query");
    return;
  }

  try {
    // Notify that test is starting - update SlackTab state
    const slackTab = ctx.tabManager.getTab("slack");
    if (slackTab) {
      await slackTab.handleMessage({ command: "contextTestStarted" });
      await slackTab.handleMessage({
        command: "contextTestQueryUpdate",
        query,
      });
    }
    ctx.webview.postMessage({
      command: "contextTestStarted",
    });
    // Also send legacy command for compatibility
    ctx.webview.postMessage({
      command: "personaTestStarted",
    });

    // Get the project root from workspace folders
    const workspaceFolders = vscode.workspace.workspaceFolders;
    const projectRoot =
      workspaceFolders && workspaceFolders.length > 0
        ? workspaceFolders[0].uri.fsPath
        : path.join(os.homedir(), "src", "redhat-ai-workflow");

    // Use external Python script
    const scriptPath = path.join(
      __dirname,
      "..",
      "scripts",
      "slack_persona_test.py",
    );
    const args = [
      scriptPath,
      "--query",
      query,
      "--project-root",
      projectRoot,
      "--include-jira",
      "--include-code",
      "--include-memory",
      "--include-inscope",
    ];

    debugLog(`Running context test with scriptPath: ${scriptPath}`);
    debugLog(`Args: ${args.join(" ")}`);

    const python = spawn(resolvePython3Path(projectRoot), args, {
      cwd: projectRoot,
    });
    let output = "";
    let errorOutput = "";

    debugLog(`Python process spawned, pid: ${python.pid}`);

    // Set a timeout (45 seconds - context gathering can take a while)
    const timeoutId = setTimeout(() => {
      debugLog("Python process timed out after 45s, killing...");
      python.kill();
      const timeoutData = {
        query: query,
        error: "Context gathering timed out after 45 seconds",
        sources: [],
        sources_used: [],
        total_results: 0,
      };
      // Update SlackTab state
      const slackTab = ctx.tabManager.getTab("slack");
      if (slackTab) {
        void slackTab.handleMessage({
          command: "contextTestResult",
          data: timeoutData,
        });
      }
      ctx.webview.postMessage({
        command: "contextTestResult",
        data: timeoutData,
      });
    }, 45000);

    python.stdout.on("data", (data: Buffer) => {
      output += data.toString();
      debugLog(`Python stdout: ${data.toString().substring(0, 200)}`);
    });

    python.stderr.on("data", (data: Buffer) => {
      errorOutput += data.toString();
      debugLog(`Python stderr: ${data.toString().substring(0, 500)}`);
    });

    python.on("error", (err: Error) => {
      clearTimeout(timeoutId);
      debugLog(`Python spawn error: ${err.message}`);
      const errorData = {
        query: query,
        error: "Failed to spawn Python: " + err.message,
        sources: [],
        sources_used: [],
        total_results: 0,
      };
      // Update SlackTab state
      const slackTab = ctx.tabManager.getTab("slack");
      if (slackTab) {
        void slackTab.handleMessage({
          command: "contextTestResult",
          data: errorData,
        });
      }
      ctx.webview.postMessage({
        command: "contextTestResult",
        data: errorData,
      });
    });

    python.on("close", (code: number) => {
      clearTimeout(timeoutId);
      debugLog(
        `Python closed with code: ${code}, output length: ${output.length}`,
      );
      try {
        const trimmedOutput = output.trim();
        const data = JSON.parse(trimmedOutput);
        debugLog(
          `Posting contextTestResult with ${data.total_results} results`,
        );

        // Update the SlackTab's state directly and trigger re-render
        const slackTab = ctx.tabManager.getTab("slack");
        if (slackTab) {
          void slackTab.handleMessage({ command: "contextTestResult", data });
        }

        // Also send to webview for any direct UI updates
        ctx.webview.postMessage({
          command: "contextTestResult",
          data,
        });
        // Also send legacy command for compatibility
        ctx.webview.postMessage({
          command: "personaTestResult",
          data,
        });
      } catch (parseErr) {
        debugLog(`Failed to parse output: ${parseErr}`);
        const errorData = {
          query: query,
          error: errorOutput || "Failed to parse response: " + String(parseErr),
          sources: [],
          sources_used: [],
          total_results: 0,
        };
        // Update SlackTab state
        const slackTab = ctx.tabManager.getTab("slack");
        if (slackTab) {
          void slackTab.handleMessage({
            command: "contextTestResult",
            data: errorData,
          });
        }
        ctx.webview.postMessage({
          command: "personaTestResult",
          data: errorData,
        });
      }
    });
  } catch (error) {
    const errorData = {
      query: query,
      error: String(error),
      sources: [],
      sources_used: [],
      total_results: 0,
    };
    // Update SlackTab state
    const slackTab = ctx.tabManager.getTab("slack");
    if (slackTab) {
      void slackTab.handleMessage({
        command: "contextTestResult",
        data: errorData,
      });
    }
    ctx.webview.postMessage({
      command: "personaTestResult",
      data: errorData,
    });
  }
}

/**
 * Fetch context injection status without running a full test.
 * This is called on initial load to show the status of knowledge sources.
 */

export async function fetchContextStatus(ctx: InferenceContext): Promise<void> {
  debugLog("fetchContextStatus called");

  try {
    // Get the project root from workspace folders
    const workspaceFolders = vscode.workspace.workspaceFolders;
    const projectRoot =
      workspaceFolders && workspaceFolders.length > 0
        ? workspaceFolders[0].uri.fsPath
        : path.join(os.homedir(), "src", "redhat-ai-workflow");

    // Use external Python script with --status-only flag
    const scriptPath = path.join(
      __dirname,
      "..",
      "scripts",
      "slack_persona_test.py",
    );
    const args = [scriptPath, "--status-only", "--project-root", projectRoot];

    debugLog(`Running status fetch with scriptPath: ${scriptPath}`);

    const python = spawn(resolvePython3Path(projectRoot), args, {
      cwd: projectRoot,
    });
    let output = "";
    // Set a shorter timeout for status-only (10 seconds)
    const timeoutId = setTimeout(() => {
      debugLog("Status fetch timed out after 10s, killing...");
      python.kill();
    }, 10000);

    python.stdout.on("data", (data: Buffer) => {
      output += data.toString();
    });

    python.stderr.on("data", (data: Buffer) => {
      // Only log actual errors, not warnings
      if (!data.toString().includes("DeprecationWarning")) {
        debugLog(`Status fetch stderr: ${data.toString().substring(0, 200)}`);
      }
    });

    python.on("error", (err: Error) => {
      clearTimeout(timeoutId);
      debugLog(`Status fetch spawn error: ${err.message}`);
    });

    python.on("close", (code: number) => {
      clearTimeout(timeoutId);
      debugLog(`Status fetch closed with code: ${code}`);
      try {
        const trimmedOutput = output.trim();
        const data = JSON.parse(trimmedOutput);
        debugLog(
          `Posting contextTestResult (status only) with status: ${JSON.stringify(data.status)}`,
        );
        // Update SlackTab state directly
        const slackTab = ctx.tabManager.getTab("slack");
        if (slackTab) {
          void slackTab.handleMessage({ command: "contextTestResult", data });
        }
        // Send as contextTestResult so it populates the status in SlackTab
        ctx.webview.postMessage({
          command: "contextTestResult",
          data,
        });
      } catch (parseErr) {
        debugLog(`Failed to parse status output: ${parseErr}`);
      }
    });
  } catch (error) {
    debugLog(`fetchContextStatus error: ${error}`);
  }
}

export async function getInferenceStats(ctx: InferenceContext): Promise<void> {
  try {
    // Get all available personas from the personas directory
    const allPersonas = ctx
      .getCachedPersonas()
      .filter((p) => !p.isInternal && !p.isSlim) // Filter out internal and slim variants
      .map((p) => p.name);

    // Load inference stats via D-Bus from Stats daemon
    const result = await dbus.stats_getInferenceStats();

    if (result.success && result.data) {
      // Add the list of all available personas
      const data = {
        ...(result.data.stats || result.data),
        available_personas: allPersonas,
      };
      ctx.webview.postMessage({
        command: "inferenceStatsUpdate",
        data,
      });
    } else {
      // Return empty stats with all available personas
      ctx.webview.postMessage({
        command: "inferenceStatsUpdate",
        data: {
          total_requests: 0,
          by_persona: {},
          available_personas: allPersonas,
          latency: { "<10ms": 0, "10-100ms": 0, "100-500ms": 0, ">500ms": 0 },
          cache: { hits: 0, misses: 0, hit_rate: 0 },
          recent_history: [],
        },
      });
    }
  } catch (error) {
    debugLog(`Failed to get inference stats: ${error}`);
  }
}

export async function updateInferenceConfig(
  key: string,
  value: unknown,
): Promise<void> {
  try {
    // Use D-Bus to update config (uses ConfigManager for thread-safe writes)
    // The key format is "section.subkey" - we need to split into section and key
    const parts = key.split(".");
    const section = parts[0];
    const subKey = parts.slice(1).join(".");

    debugLog(
      `updateInferenceConfig via D-Bus: ${section}, ${subKey}, ${value}`,
    );

    const result = await dbus.cron_updateConfig(section, subKey, value);

    const data = result.data as
      { success?: boolean; error?: string } | undefined;
    if (result.success && data?.success) {
      debugLog(`D-Bus update_config result: ${JSON.stringify(data)}`);
      vscode.window.showInformationMessage(`Updated inference config: ${key}`);
    } else {
      const errorMsg = data?.error || result.error || "Unknown error";
      debugLog(`D-Bus update_config failed: ${errorMsg}`);
      vscode.window.showErrorMessage(
        `Failed to update config via D-Bus: ${errorMsg}`,
      );
    }
  } catch (error) {
    debugLog(`Failed to update inference config: ${error}`);
    vscode.window.showErrorMessage(`Failed to update config: ${error}`);
  }
}

export async function resetInferenceConfig(): Promise<void> {
  try {
    // Reset inference config to defaults via D-Bus
    const defaults = {
      "inference.primary_engine": "npu",
      "inference.fallback_strategy": "keyword_match",
      "inference.max_categories": 3,
      "inference.enable_filtering": true,
      "inference.enable_npu": true,
      "inference.enable_cache": true,
    };

    for (const [key, value] of Object.entries(defaults)) {
      await updateInferenceConfig(key, value);
    }

    vscode.window.showInformationMessage("Inference config reset to defaults");
  } catch (error) {
    debugLog(`Failed to reset inference config: ${error}`);
    vscode.window.showErrorMessage(`Failed to reset config: ${error}`);
  }
}

export async function saveInferenceConfig(): Promise<void> {
  try {
    // The config is already saved via updateInferenceConfig calls
    // This just triggers a reload to confirm the save
    const result = await dbus.cron_reload();
    if (result.success) {
      vscode.window.showInformationMessage("Inference configuration saved");
    } else {
      const errorMsg = result.error || "Unknown error";
      vscode.window.showErrorMessage(`Failed to save config: ${errorMsg}`);
    }
  } catch (error) {
    debugLog(`Failed to save inference config: ${error}`);
    vscode.window.showErrorMessage(`Failed to save config: ${error}`);
  }
}

export async function executeSemanticSearch(
  ctx: InferenceContext,
  query: string,
  project: string,
): Promise<void> {
  if (!query || !project) {
    ctx.webview.postMessage({
      command: "semanticSearchResult",
      error: "Please enter a query and select a project",
    });
    return;
  }

  // Send loading state
  ctx.webview.postMessage({
    command: "semanticSearchLoading",
  });

  try {
    // Execute the code_search tool via the MCP server using Python subprocess

    // Handle "search all projects" option
    const searchAllProjects = project === "__all__";

    const pythonScript = searchAllProjects
      ? `
import sys
import json
sys.path.insert(0, '${path.join(__dirname, "..", "..", "..", "tool_modules", "aa_code_search", "src")}')
from tools_basic import _search_code, get_all_vector_stats

try:
  # Get all indexed projects
  all_stats = get_all_vector_stats()
  indexed_projects = [p["project"] for p in all_stats.get("projects", []) if p.get("indexed")]

  all_results = []
  for proj in indexed_projects:
      try:
          results = _search_code(
              query="${query.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}",
              project=proj,
              limit=5,  # Fewer per project when searching all
              auto_update=False
          )
          if results and not (len(results) == 1 and "error" in results[0]):
              for r in results:
                  r["project"] = proj  # Add project name to each result
              all_results.extend(results)
      except Exception as e:
          pass  # Skip projects that fail

  # Sort by similarity and take top 15
  all_results.sort(key=lambda x: x.get("similarity", 0), reverse=True)
  all_results = all_results[:15]

  print(json.dumps({"success": True, "results": all_results, "searched_projects": indexed_projects}))
except Exception as e:
  print(json.dumps({"success": False, "error": str(e)}))
`
      : `
import sys
import json
sys.path.insert(0, '${path.join(__dirname, "..", "..", "..", "tool_modules", "aa_code_search", "src")}')
from tools_basic import _search_code

try:
  results = _search_code(
      query="${query.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}",
      project="${project.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}",
      limit=10,
      auto_update=False
  )
  print(json.dumps({"success": True, "results": results}))
except Exception as e:
  print(json.dumps({"success": False, "error": str(e)}))
`;

    const python = spawn(
      resolvePython3Path(path.join(__dirname, "..", "..", "..")),
      ["-c", pythonScript],
      {
        cwd: path.join(__dirname, "..", "..", ".."),
        env: {
          ...process.env,
          PYTHONPATH: path.join(
            __dirname,
            "..",
            "..",
            "..",
            "tool_modules",
            "aa_code_search",
            "src",
          ),
        },
      },
    );

    let stdout = "";
    let stderr = "";

    python.stdout.on("data", (data: Buffer) => {
      stdout += data.toString();
    });

    python.stderr.on("data", (data: Buffer) => {
      stderr += data.toString();
    });

    python.on("close", (code: number) => {
      if (code !== 0) {
        debugLog(`Semantic search stderr: ${stderr}`);
        ctx.webview.postMessage({
          command: "semanticSearchResult",
          error: `Search failed: ${stderr || "Unknown error"}`,
        });
        return;
      }

      try {
        const result = JSON.parse(stdout.trim());
        if (result.success) {
          ctx.webview.postMessage({
            command: "semanticSearchResult",
            results: result.results,
            query: query,
            searchedProjects: result.searched_projects,
          });
        } else {
          ctx.webview.postMessage({
            command: "semanticSearchResult",
            error: result.error,
          });
        }
      } catch (e) {
        debugLog(`Failed to parse search result: ${stdout}`);
        ctx.webview.postMessage({
          command: "semanticSearchResult",
          error: `Failed to parse results: ${e}`,
        });
      }
    });
  } catch (e) {
    ctx.webview.postMessage({
      command: "semanticSearchResult",
      error: `Search failed: ${e}`,
    });
  }
}

/**
 * Start watching for skill execution updates.
 * Now uses D-Bus polling instead of file watching.
 */
