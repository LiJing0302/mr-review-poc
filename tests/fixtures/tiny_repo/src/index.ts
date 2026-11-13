import { ChatScreen } from "./screens/ChatScreen";
import { HistoryScreen } from "./screens/HistoryScreen";
import { ROUTES } from "./nav";

export function createApp(): { chat: ChatScreen; history: HistoryScreen } {
  void ROUTES;
  return { chat: new ChatScreen(), history: new HistoryScreen() };
}
