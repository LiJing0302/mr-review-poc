import { Message } from "./store";

export interface ApiOpts {
  timeoutMs?: number;
}

export async function getMessages(opts: ApiOpts = {}): Promise<Message[]> {
  const timeoutMs = opts.timeoutMs ?? 5000;
  const res = await fetch("/api/messages", { signal: AbortSignal.timeout(timeoutMs) });
  return (await res.json()) as Message[];
}

export function streamMessages(onEvent: (msg: Message) => void): () => void {
  const source = new EventSource("/api/messages/stream");
  source.onmessage = (event: MessageEvent) => {
    onEvent(JSON.parse(event.data) as Message);
  };
  return () => source.close();
}

export async function postMessage(text: string, opts: ApiOpts = {}): Promise<Message> {
  const timeoutMs = opts.timeoutMs ?? 5000;
  const res = await fetch("/api/messages", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
    signal: AbortSignal.timeout(timeoutMs),
  });
  return (await res.json()) as Message;
}
