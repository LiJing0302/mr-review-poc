import { sendMessage, clearHistory } from "./chat";
import { store } from "./store";

// Minimal test (no runner): asserts are plain throws so the file typechecks
// and the Fact Engine can map "sendMessage has a test" via codegraph affected.
export async function testSendMessage(): Promise<void> {
  const msg = await sendMessage("hello", { retry: false });
  if (msg.text !== "hello") {
    throw new Error("sendMessage did not store the message");
  }
  if (store.getAll().length !== 1) {
    throw new Error("store should hold one message");
  }
  clearHistory();
  if (store.getAll().length !== 0) {
    throw new Error("clearHistory did not clear the store");
  }
}
