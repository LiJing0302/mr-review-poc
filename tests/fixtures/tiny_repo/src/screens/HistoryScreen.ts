import { store, Message } from "../store";

/** History screen: reads the store and can restore a previous session. */
export class HistoryScreen {
  private messages: Message[] = [];

  mount(): void {
    this.messages = store.getAll();
  }

  restoreSession(snapshot: Message[]): void {
    // NOTE: restore replaces the visible list; whether it should also
    // re-subscribe or re-emit is a product decision, not a fact.
    this.messages = [...snapshot];
  }
}
