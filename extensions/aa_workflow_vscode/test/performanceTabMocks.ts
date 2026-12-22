export interface DbusCall {
  method: string;
  args: unknown[];
}

export interface MockDbusResult {
  success: boolean;
  data?: unknown;
  error?: string;
}

export const openedUrls: string[] = [];
export const infoMessages: string[] = [];
export const warningMessages: string[] = [];
export const errorMessages: string[] = [];
export const dbusCalls: DbusCall[] = [];
export const dbusResponses = new Map<string, MockDbusResult>();
export let inputBoxResponse: string | undefined = "Added test note";

export function setInputBoxResponse(value: string | undefined): void {
  inputBoxResponse = value;
}

export function resetMocks(): void {
  openedUrls.length = 0;
  infoMessages.length = 0;
  warningMessages.length = 0;
  errorMessages.length = 0;
  dbusCalls.length = 0;
  dbusResponses.clear();
  inputBoxResponse = "Added test note";
}

function recordDbusCall(
  method: string,
  args: unknown[],
): Promise<MockDbusResult> {
  dbusCalls.push({ method, args });
  return Promise.resolve(
    dbusResponses.get(method) ?? { success: true, data: {} },
  );
}

export const mockVscode = {
  Uri: {
    parse(value: string): { toString(): string } {
      return { toString: () => value };
    },
    file(value: string): { toString(): string } {
      return { toString: () => `file://${value}` };
    },
  },
  env: {
    openExternal(uri: { toString(): string }): Promise<boolean> {
      openedUrls.push(uri.toString());
      return Promise.resolve(true);
    },
  },
  window: {
    showInformationMessage(message: string): Promise<undefined> {
      infoMessages.push(message);
      return Promise.resolve(undefined);
    },
    showWarningMessage(message: string): Promise<undefined> {
      warningMessages.push(message);
      return Promise.resolve(undefined);
    },
    showErrorMessage(message: string): Promise<undefined> {
      errorMessages.push(message);
      return Promise.resolve(undefined);
    },
    showInputBox(): Promise<string | undefined> {
      return Promise.resolve(inputBoxResponse);
    },
  },
};

export const mockDbus = {
  stats_getState: (...args: unknown[]) =>
    recordDbusCall("stats_getState", args),
  stats_getCapturedDays: (...args: unknown[]) =>
    recordDbusCall("stats_getCapturedDays", args),
  stats_getIssueHierarchy: (...args: unknown[]) =>
    recordDbusCall("stats_getIssueHierarchy", args),
  stats_getCompetencyEvidence: (...args: unknown[]) =>
    recordDbusCall("stats_getCompetencyEvidence", args),
  stats_getScoringConfig: (...args: unknown[]) =>
    recordDbusCall("stats_getScoringConfig", args),
  stats_getDayDetail: (...args: unknown[]) =>
    recordDbusCall("stats_getDayDetail", args),
  stats_collectDaily: (...args: unknown[]) =>
    recordDbusCall("stats_collectDaily", args),
  stats_backfill: (...args: unknown[]) =>
    recordDbusCall("stats_backfill", args),
  stats_backfillExecutiveEmails: (...args: unknown[]) =>
    recordDbusCall("stats_backfillExecutiveEmails", args),
  stats_exportReport: (...args: unknown[]) =>
    recordDbusCall("stats_exportReport", args),
  stats_logActivity: (...args: unknown[]) =>
    recordDbusCall("stats_logActivity", args),
  stats_evaluateAll: (...args: unknown[]) =>
    recordDbusCall("stats_evaluateAll", args),
  stats_getQuestionSummary: (...args: unknown[]) =>
    recordDbusCall("stats_getQuestionSummary", args),
  stats_addNote: (...args: unknown[]) => recordDbusCall("stats_addNote", args),
  stats_evaluateQuestion: (...args: unknown[]) =>
    recordDbusCall("stats_evaluateQuestion", args),
  stats_setScoringConfig: (...args: unknown[]) =>
    recordDbusCall("stats_setScoringConfig", args),
  stats_resetScoringConfig: (...args: unknown[]) =>
    recordDbusCall("stats_resetScoringConfig", args),
};

export function mockCreateLogger(): {
  log: () => void;
  info: () => void;
  warn: () => void;
  error: () => void;
} {
  return {
    log: () => {},
    info: () => {},
    warn: () => {},
    error: () => {},
  };
}

export abstract class MockBaseTab {
  public renderNotifications = 0;
  public readonly config: { id: string; label: string; icon: string };

  constructor(config: { id: string; label: string; icon: string }) {
    this.config = config;
  }

  protected notifyNeedsRender(): void {
    this.renderNotifications += 1;
  }

  protected escapeHtml(value: string): string {
    return value;
  }

  protected getEmptyStateHtml(icon: string, message: string): string {
    return `${icon}:${message}`;
  }

  async refresh(): Promise<void> {
    await this.loadData();
    this.notifyNeedsRender();
  }

  abstract loadData(): Promise<void>;
  abstract getContent(): string;
}
