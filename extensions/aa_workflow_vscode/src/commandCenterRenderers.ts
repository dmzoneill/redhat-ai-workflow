/**
 * HTML rendering helpers for the Personas, Workspaces, and Sessions views
 * in the Command Center panel.
 */

import type {
  ChatSession,
  PersonaCC as Persona,
  WorkspaceExportedState,
  WorkspaceState,
} from "./data/types";
import {
  formatRelativeTime,
  getGroupColor,
  getGroupIcon,
  getPersonaColor,
  getPersonaIcon,
} from "./commandCenterTypes";

export interface WorkspaceRenderContext {
  workspaceState: WorkspaceExportedState | null;
  sessionViewMode: "card" | "table";
  getSkillsForPersona: (personaName: string) => string[];
  getToolCountForPersona: (personaName: string) => number;
}

export function renderPersonaCards(
  personas: Persona[],
  activeAgent: { name: string },
): string {
  return personas
    .map((persona) => {
      const isActive =
        activeAgent.name === persona.name ||
        activeAgent.name === persona.fileName;
      const displayFileName = persona.fileName || persona.name;
      const typeBadge = persona.isSlim
        ? '<span class="persona-type-badge slim">slim</span>'
        : persona.isInternal
          ? '<span class="persona-type-badge internal">internal</span>'
          : persona.isAgent
            ? '<span class="persona-type-badge agent">agent</span>'
            : "";

      const toolTags = persona.tools
        .slice(0, 6)
        .map((t) => `<span class="persona-tag tool">${t}</span>`)
        .join("");
      const moreTools =
        persona.tools.length > 6
          ? `<span class="persona-tag">+${persona.tools.length - 6} more</span>`
          : "";
      const noTools =
        persona.tools.length === 0
          ? '<span class="persona-tag empty">none defined</span>'
          : "";

      const skillTags = persona.skills
        .slice(0, 8)
        .map((s) => `<span class="persona-tag skill">${s}</span>`)
        .join("");
      const moreSkills =
        persona.skills.length > 8
          ? `<span class="persona-tag">+${persona.skills.length - 8} more</span>`
          : "";
      const noSkills =
        persona.skills.length === 0
          ? '<span class="persona-tag empty">all skills</span>'
          : "";

      return `
    <div class="persona-card ${isActive ? "active" : ""} ${persona.isSlim ? "slim" : ""} ${persona.isInternal ? "internal" : ""} ${persona.isAgent ? "agent" : ""}" data-persona="${displayFileName}">
      <div class="persona-header">
        <div class="persona-icon ${getPersonaColor(persona.name)}">
          ${getPersonaIcon(persona.name)}
        </div>
        <div class="persona-info">
          <div class="persona-name">${persona.name}${typeBadge}</div>
          <div class="persona-desc">${persona.description || displayFileName}</div>
        </div>
        ${isActive ? '<span class="persona-active-badge">Active</span>' : ""}
      </div>
      <div class="persona-body">
        <div class="persona-section">
          <div class="persona-section-title">🔧 Tools (${persona.toolCount}) from ${persona.tools.length} modules</div>
          <div class="persona-tags">
            ${toolTags}${moreTools}${noTools}
          </div>
        </div>
        <div class="persona-section">
          <div class="persona-section-title">⚡ Skills (${persona.skills.length})</div>
          <div class="persona-tags">
            ${skillTags}${moreSkills}${noSkills}
          </div>
        </div>
      </div>
      <div class="persona-footer">
        <button class="btn btn-${isActive ? "ghost" : "primary"} btn-small" data-action="loadPersona" data-persona="${displayFileName}" ${isActive ? "disabled" : ""}>
          ${isActive ? "✓ Active" : "🔄 Load"}
        </button>
        <button class="btn btn-ghost btn-small" data-action="viewPersonaFile" data-persona="${displayFileName}">
          📄 View Config
        </button>
      </div>
    </div>
    `;
    })
    .join("");
}

export function renderWorkspaces(ctx: WorkspaceRenderContext): string {
  // Always try to render sessions grouped (shows Cursor chats if no MCP sessions)
  if (ctx.sessionViewMode === "table") {
    return renderSessionsTable(ctx);
  }
  return renderSessionsGrouped(ctx);
}

export function renderSessionsTable(ctx: WorkspaceRenderContext): string {
  // Collect all sessions for table view
  const allSessions: Array<{
    session: ChatSession;
    workspaceUri: string;
    workspaceProject: string | null;
    isActive: boolean;
  }> = [];

  // Get the active session ID from workspace state (synced from Cursor's lastFocusedComposerIds)
  if (ctx.workspaceState) {
    for (const [uri, ws] of Object.entries(ctx.workspaceState)) {
      const sessions = ws.sessions || {};
      for (const [sid, session] of Object.entries(sessions)) {
        allSessions.push({
          session: session as ChatSession,
          workspaceUri: uri,
          workspaceProject: ws.project,
          isActive: sid === ws.active_session_id,
        });
      }
    }
  }

  if (allSessions.length === 0) {
    return `
      <div class="empty-state">
        <div class="empty-state-icon">💬</div>
        <div>No active sessions</div>
        <div class="text-sm mt-8">
          Start a session with <code>session_start()</code> in a Cursor chat
        </div>
      </div>
    `;
  }

  // Sort by last activity (most recent first)
  allSessions.sort((a, b) => {
    const aTime = a.session?.last_activity
      ? new Date(a.session.last_activity).getTime()
      : 0;
    const bTime = b.session?.last_activity
      ? new Date(b.session.last_activity).getTime()
      : 0;
    return bTime - aTime;
  });

  // If no active session from Cursor, mark the most recent as active
  const hasActiveSession = allSessions.some((s) => s.isActive);
  if (!hasActiveSession && allSessions.length > 0) {
    allSessions[0].isActive = true;
  }

  return `
    <div class="sessions-table-container">
      <table class="data-table sessions-data-table">
        <thead>
          <tr>
            <th class="col-icon"></th>
            <th class="col-name text-left">Name</th>
            <th class="col-project">Project</th>
            <th class="col-persona">Persona</th>
            <th class="col-issue">Issue</th>
            <th class="col-time">Last Active</th>
            <th class="col-count">Tools</th>
            <th class="col-count">Skills</th>
            <th class="col-actions">Actions</th>
          </tr>
        </thead>
        <tbody>
          ${allSessions
            .map((item) => {
              const session = item.session;
              const sessionId = session.session_id;
              const persona = session.persona || "developer";
              const personaIcon = getPersonaIcon(persona);
              const personaColor = getPersonaColor(persona);
              // Dual tool count: show dynamic (filtered) if available, else static (baseline)
              // If no tool count stored, calculate from persona's tool modules
              const isDynamic = (session.dynamic_tool_count ?? 0) > 0;
              let toolCount =
                session.tool_count ??
                session.static_tool_count ??
                session.active_tools?.length ??
                0;
              if (toolCount === 0) {
                // Fallback: calculate from persona's tool modules
                toolCount = ctx.getToolCountForPersona(persona);
              }
              const toolLabel = isDynamic ? `${toolCount} ⚡` : `${toolCount}`;
              const toolTitle = isDynamic
                ? `${toolCount} tools (filtered for context)`
                : `${toolCount} tools available for ${persona}`;
              // Get skills for this persona
              const skills = ctx.getSkillsForPersona(persona);
              const skillsCount = skills.length > 0 ? skills.length : "all";
              const skillsTitle =
                skills.length > 0
                  ? `${skills.length} skills: ${skills.join(", ")}`
                  : "All skills available";
              const lastActivity = session.last_activity
                ? formatRelativeTime(session.last_activity)
                : "Unknown";
              const sessionName =
                session.name || `Session ${sessionId.substring(0, 6)}`;
              const sessionProject =
                session.project || item.workspaceProject || "-";
              const issueKeys = session.issue_key
                ? session.issue_key.split(", ")
                : [];

              return `
            <tr class="${item.isActive ? "row-active" : ""}" data-session-id="${sessionId}">
              <td><span class="persona-icon-small ${personaColor}">${personaIcon}</span></td>
              <td class="text-left">
                <span class="clickable" data-action="openChatSession" data-session-id="${sessionId}" data-session-name="${sessionName.replace(/"/g, "&quot;")}" title="Click to find this chat">
                  <strong>${sessionName}</strong>
                </span>
                ${item.isActive ? ' <span class="active-badge-small">Active</span>' : ""}
              </td>
              <td>${sessionProject}</td>
              <td><span class="persona-badge-small ${personaColor}">${persona}</span></td>
              <td class="issue-cell">${issueKeys.length > 0 ? `<div class="issue-badges-container">${issueKeys.map((k) => `<a href="https://issues.redhat.com/browse/${k}" class="issue-badge-small issue-link" title="Open ${k} in Jira">${k}</a>`).join("")}</div>` : "-"}</td>
              <td>${lastActivity}</td>
              <td title="${toolTitle}">${toolLabel}</td>
              <td title="${skillsTitle}">${skillsCount}</td>
              <td>
                <button class="btn btn-ghost btn-small" data-action="copySessionId" data-session-id="${sessionId}" title="Copy Session ID">📋</button>
                <button class="btn btn-ghost btn-small" data-action="viewSessionTools" data-session-id="${sessionId}" title="View Tools">🔧</button>
                ${session.meeting_references && session.meeting_references.length > 0 ? `<button class="btn btn-ghost btn-small meeting-notes-btn" data-action="viewMeetingNotes" data-session-id="${sessionId}" title="View ${session.meeting_references.length} meeting(s) where issues were discussed">📝</button>` : ""}
              </td>
            </tr>
            `;
            })
            .join("")}
        </tbody>
      </table>
    </div>
  `;
}

export function renderSessionsGrouped(ctx: WorkspaceRenderContext): string {
  // Only show initialized MCP sessions
  const allSessions: Array<{
    session: ChatSession;
    workspaceUri: string;
    workspaceProject: string | null;
    isActive: boolean;
  }> = [];

  if (ctx.workspaceState) {
    for (const [uri, ws] of Object.entries(ctx.workspaceState)) {
      const sessions = ws.sessions || {};
      for (const [sid, session] of Object.entries(sessions)) {
        allSessions.push({
          session: session as ChatSession,
          workspaceUri: uri,
          workspaceProject: ws.project,
          isActive: sid === ws.active_session_id, // From Cursor's lastFocusedComposerIds
        });
      }
    }
  }

  if (allSessions.length === 0) {
    return `
      <div class="empty-state">
        <div class="empty-state-icon">💬</div>
        <div>No active sessions</div>
        <div class="text-sm mt-8">
          Start a session with <code>session_start()</code> in a Cursor chat
        </div>
      </div>
    `;
  }

  // Sort all sessions by last_activity to find the most recent one
  allSessions.sort((a, b) => {
    const aTime = a.session?.last_activity
      ? new Date(a.session.last_activity).getTime()
      : 0;
    const bTime = b.session?.last_activity
      ? new Date(b.session.last_activity).getTime()
      : 0;
    return bTime - aTime;
  });

  // If no active session from Cursor, mark the most recent as active
  const hasActiveSession = allSessions.some((s) => s.isActive);
  if (!hasActiveSession && allSessions.length > 0) {
    allSessions[0].isActive = true;
  }

  // Group sessions by project
  const groups: Map<string, typeof allSessions> = new Map();

  for (const item of allSessions) {
    const groupKey =
      item.session?.project || item.workspaceProject || "No Project";
    if (!groups.has(groupKey)) {
      groups.set(groupKey, []);
    }
    groups.get(groupKey)!.push(item);
  }

  const sortedGroups = Array.from(groups.entries()).sort((a, b) => {
    if (a[0] === "No Project") return 1;
    if (b[0] === "No Project") return -1;
    return a[0].localeCompare(b[0]);
  });

  return sortedGroups
    .map(([groupName, items]) => {
      const groupIcon = getGroupIcon(groupName);
      const groupColor = getGroupColor(groupName);

      // Sort within group by last_activity (already sorted globally, but re-sort for display)
      items.sort((a, b) => {
        const aTime = a.session?.last_activity
          ? new Date(a.session.last_activity).getTime()
          : 0;
        const bTime = b.session?.last_activity
          ? new Date(b.session.last_activity).getTime()
          : 0;
        return bTime - aTime;
      });

      const sessionsHtml = items
        .map((item) =>
          renderSessionCard(
            ctx,
            item.session!.session_id,
            item.session!,
            item.isActive,
          ),
        )
        .join("");

      return `
      <div class="session-group">
        <div class="session-group-header ${groupColor}">
          <span class="group-icon">${groupIcon}</span>
          <span class="group-name">${groupName}</span>
          <span class="group-count">${items.length} session${items.length !== 1 ? "s" : ""}</span>
        </div>
        <div class="session-group-content">
          ${sessionsHtml}
        </div>
      </div>
    `;
    })
    .join("");
}

export function renderWorkspaceCard(
  ctx: WorkspaceRenderContext,
  uri: string,
  ws: WorkspaceState,
): string {
  const project = ws.project || "No project";
  const shortUri = uri.replace("file://", "").split("/").slice(-2).join("/");
  const isAutoDetected = ws.is_auto_detected ? " (auto)" : "";
  const lastActivity = ws.last_activity
    ? formatRelativeTime(ws.last_activity)
    : "Unknown";
  const sessionCount = Object.keys(ws.sessions || {}).length;

  // Render sessions within this workspace
  const sessionsHtml = renderWorkspaceSessions(ctx, ws);

  return `
    <div class="workspace-card" data-workspace-uri="${uri}">
      <div class="workspace-header">
        <div class="workspace-icon cyan">📁</div>
        <div class="workspace-info">
          <div class="workspace-project">${project}${isAutoDetected}</div>
          <div class="workspace-uri" title="${uri}">${shortUri}</div>
        </div>
        <div class="workspace-badge">${sessionCount} session${sessionCount !== 1 ? "s" : ""}</div>
      </div>
      <div class="workspace-body">
        <div class="workspace-row">
          <span class="workspace-label">Last Active</span>
          <span class="workspace-value">${lastActivity}</span>
        </div>
        ${sessionsHtml}
      </div>
      <div class="workspace-footer">
        <button class="btn btn-ghost btn-small" data-action="removeWorkspace" data-uri="${uri}">
          🗑️ Remove Workspace
        </button>
      </div>
    </div>
  `;
}

export function renderWorkspaceSessions(
  ctx: WorkspaceRenderContext,
  ws: WorkspaceState,
): string {
  const sessions = ws.sessions || {};
  const sessionEntries = Object.entries(sessions);

  if (sessionEntries.length === 0) {
    return `<div class="no-sessions">No active sessions. Run session_start() in a chat.</div>`;
  }

  // Sort by last_activity, most recent first
  sessionEntries.sort((a, b) => {
    const aTime = a[1].last_activity
      ? new Date(a[1].last_activity).getTime()
      : 0;
    const bTime = b[1].last_activity
      ? new Date(b[1].last_activity).getTime()
      : 0;
    return bTime - aTime;
  });

  return `
    <div class="sessions-container">
      <div class="sessions-header">💬 Chat Sessions</div>
      ${sessionEntries.map(([sid, session]) => renderSessionCard(ctx, sid, session, ws.active_session_id === sid)).join("")}
    </div>
  `;
}

export function renderSessionCard(
  ctx: WorkspaceRenderContext,
  sessionId: string,
  session: ChatSession,
  isActive: boolean,
): string {
  const persona = session.persona || "developer";
  const personaIcon = getPersonaIcon(persona);
  const personaColor = getPersonaColor(persona);
  // Dual tool count: show dynamic (filtered) if available, else static (baseline)
  // If no tool count stored, calculate from persona's tool modules
  const isDynamic = (session.dynamic_tool_count ?? 0) > 0;
  let toolCount =
    session.tool_count ??
    session.static_tool_count ??
    session.active_tools?.length ??
    0;
  if (toolCount === 0) {
    // Fallback: calculate from persona's tool modules
    toolCount = ctx.getToolCountForPersona(persona);
  }
  const toolLabel = isDynamic
    ? `${toolCount} (filtered)`
    : `${toolCount} available`;
  const lastActivity = session.last_activity
    ? formatRelativeTime(session.last_activity)
    : "Unknown";
  const sessionName = session.name || `Session ${sessionId.substring(0, 6)}`;
  const activeClass = isActive ? "session-active" : "";

  // Per-session project support
  const sessionProject = session.project || null;
  const isProjectAutoDetected = session.is_project_auto_detected || false;
  const projectSuffix = isProjectAutoDetected ? " (auto)" : "";

  // Format last tool info
  const lastTool = session.last_tool || null;
  const lastToolTime = session.last_tool_time
    ? formatRelativeTime(session.last_tool_time)
    : null;
  const toolCallCount = session.tool_call_count || 0;

  // Get skills for this persona
  const skills = ctx.getSkillsForPersona(persona);
  const skillsLabel =
    skills.length > 0 ? `${skills.length} available` : "all skills";
  const skillsPreview =
    skills.length > 0
      ? skills.slice(0, 3).join(", ") +
        (skills.length > 3 ? ` +${skills.length - 3} more` : "")
      : "";

  return `
    <div class="session-card ${activeClass}" data-session-id="${sessionId}">
      <div class="session-header clickable" data-action="openChatSession" data-session-id="${sessionId}" data-session-name="${sessionName.replace(/"/g, "&quot;")}" title="Click to find this chat session">
        <div class="session-icon ${personaColor}">${personaIcon}</div>
        <div class="session-info">
          <div class="session-name">${sessionName}</div>
        </div>
        ${isActive ? '<span class="active-badge">Active</span>' : ""}
        <span class="open-chat-hint">🔍</span>
      </div>
      <div class="session-body">
        ${
          sessionProject
            ? `
        <div class="session-row">
          <span class="session-label">Project</span>
          <span class="session-value project-badge">${sessionProject}${projectSuffix}</span>
        </div>
        `
            : ""
        }
        <div class="session-row">
          <span class="session-label">Persona</span>
          <span class="session-value persona-badge ${personaColor}">${persona}</span>
        </div>
        ${
          session.issue_key
            ? `
        <div class="session-row">
          <span class="session-label">Issue${session.issue_key.includes(",") ? "s" : ""}</span>
          <span class="session-value issue-badges">${session.issue_key
            .split(", ")
            .map(
              (k: string) =>
                `<a href="https://issues.redhat.com/browse/${k}" class="issue-badge issue-link" title="Open ${k} in Jira">${k}</a>`,
            )
            .join(" ")}</span>
        </div>
        `
            : ""
        }
        ${
          session.branch
            ? `
        <div class="session-row">
          <span class="session-label">Branch</span>
          <span class="session-value branch-badge">${session.branch}</span>
        </div>
        `
            : ""
        }
        <div class="session-row">
          <span class="session-label">Tools</span>
          <span class="session-value">${toolLabel}</span>
        </div>
        <div class="session-row">
          <span class="session-label">Skills</span>
          <span class="session-value" title="${skills.join(", ") || "All skills available"}">${skillsLabel}${skillsPreview ? ` (${skillsPreview})` : ""}</span>
        </div>
        <div class="session-row">
          <span class="session-label">Last Active</span>
          <span class="session-value">${lastActivity}</span>
        </div>
        ${
          lastTool
            ? `
        <div class="session-row">
          <span class="session-label">Last Tool</span>
          <span class="session-value"><code>${lastTool}</code> ${lastToolTime ? `(${lastToolTime})` : ""}</span>
        </div>
        <div class="session-row">
          <span class="session-label">Tool Calls</span>
          <span class="session-value">${toolCallCount} total</span>
        </div>
        `
            : ""
        }
      </div>
      <div class="session-footer">
        <button class="btn btn-ghost btn-small" data-action="copySessionId" data-session-id="${sessionId}" title="Copy session ID to clipboard">
          📋 Copy ID
        </button>
        <button class="btn btn-ghost btn-small" data-action="viewSessionTools" data-session-id="${sessionId}">
          🔧 Tools
        </button>
        ${
          session.meeting_references && session.meeting_references.length > 0
            ? `
        <button class="btn btn-ghost btn-small meeting-notes-btn" data-action="viewMeetingNotes" data-session-id="${sessionId}" title="View meeting notes where issues were discussed">
          📝 Notes (${session.meeting_references.length})
        </button>
        `
            : ""
        }
        <button class="btn btn-ghost btn-small" data-action="removeSession" data-session-id="${sessionId}" data-workspace-uri="${session.workspace_uri}">
          🗑️ Remove
        </button>
      </div>
    </div>
  `;
}
