export interface MockDbusResult {
  success: boolean;
  data?: unknown;
  error?: string;
}

export const clipboardWrites: string[] = [];
export let clipboardError: Error | null = null;
export const dbusResponses = new Map<string, MockDbusResult>();
export const dbusErrors = new Map<string, Error>();

export function setClipboardError(err: Error | null): void {
  clipboardError = err;
}

export function resetMocks(): void {
  clipboardWrites.length = 0;
  clipboardError = null;
  dbusResponses.clear();
  dbusErrors.clear();
}

function callDbus(method: string): Promise<MockDbusResult> {
  const err = dbusErrors.get(method);
  if (err) {
    return Promise.reject(err);
  }
  return Promise.resolve(
    dbusResponses.get(method) ?? { success: true, data: {} },
  );
}

export const mockVscode = {
  env: {
    clipboard: {
      writeText(text: string): Promise<void> {
        if (clipboardError) {
          return Promise.reject(clipboardError);
        }
        clipboardWrites.push(text);
        return Promise.resolve();
      },
    },
  },
  commands: {
    executeCommand(): Promise<void> {
      return Promise.resolve();
    },
  },
};

export const mockDbus = {
  session_getState: () => callDbus("session_getState"),
  session_searchChats: () => callDbus("session_searchChats"),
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
