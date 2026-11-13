export interface Message {
  id: string;
  text: string;
  createdAt: number;
}

type Listener = (messages: Message[]) => void;

/** A tiny message store: create / update / clear / subscribe. */
export class ChatStore {
  private messages: Message[] = [];
  private listeners = new Set<Listener>();

  send(text: string): Message {
    const msg: Message = { id: `m${this.messages.length + 1}`, text, createdAt: Date.now() };
    this.messages = [...this.messages, msg];
    this.emit();
    return msg;
  }

  clear(): void {
    this.messages = [];
    this.emit();
  }

  getAll(): Message[] {
    return [...this.messages];
  }

  subscribe(listener: Listener): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private emit(): void {
    for (const listener of this.listeners) {
      listener(this.getAll());
    }
  }
}

export const store = new ChatStore();
