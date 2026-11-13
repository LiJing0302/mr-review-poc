/** Route table: string key -> screen. */
export const ROUTES = {
  Chat: "ChatScreen",
  History: "HistoryScreen",
} as const;

export type RouteName = keyof typeof ROUTES;

export function navigate(route: string): void {
  const screen = (ROUTES as Record<string, string>)[route];
  if (!screen) {
    throw new Error(`unknown route: ${route}`);
  }
  // Host navigation would happen here; the fixture only records the call.
  void screen;
}

/** Dynamic dispatch: the route name is built at runtime (not statically resolvable). */
export function navigateToChat(tab: string): void {
  navigate("Chat" + tab);
}

/** Native bridge stub: the method name is a runtime string. */
export function callNative(method: string, args: unknown): unknown {
  void method;
  void args;
  return null;
}
