import { store, Message } from "../store";
import { sendMessage } from "../chat";
import { navigate } from "../nav";

/** Chat screen: subscribes to the store on mount, unsubscribes on unmount. */
export class ChatScreen {
  private unsubscribe: (() => void) | null = null;
  private messages: Message[] = [];

  mount(): void {
    this.unsubscribe = store.subscribe((messages) => {
      this.messages = messages;
    });
    this.messages = store.getAll();
  }

  unmount(): void {
    if (this.unsubscribe) {
      this.unsubscribe();
      this.unsubscribe = null;
    }
  }

  async send(text: string): Promise<void> {
    await sendMessage(text);
  }

  goHistory(): void {
    navigate("History");
  }
}
