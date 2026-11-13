import { store, Message } from "./store";
import { withRetry } from "./retry";

/** Default retry behaviour for sendMessage. Flipping this changes semantics. */
export const DEFAULT_RETRY = true;

export interface SendOpts {
  retry?: boolean;
}

export async function sendMessage(msg: string, opts: SendOpts = {}): Promise<Message> {
  const retry = opts.retry ?? DEFAULT_RETRY;
  const task = async () => store.send(msg);
  if (retry) {
    return withRetry(task, { retries: 2 });
  }
  return task();
}

export function clearHistory(): void {
  store.clear();
}
