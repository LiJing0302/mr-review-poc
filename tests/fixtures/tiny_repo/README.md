# tiny-repo fixture

Synthetic TypeScript repo used by the review-4 tests. It is a *source tree*,
not a git repo: tests that need git copy it to a temp dir and `git init` there.
`node_modules/` is not committed; run `npm install` in this directory before
running the Fact Engine tests that invoke tsc / eslint / codegraph.

Contents (each file exercises a Fact Engine module):

- `src/store.ts` — ChatStore: create/update/clear/subscribe (state module).
- `src/chat.ts` — `sendMessage(msg, opts?)` with `DEFAULT_RETRY` (contract/defaults);
  `clearHistory()` has no direct test (test mapping).
- `src/retry.ts` — `withRetry` helper (impact graph callee).
- `src/api.ts` — GET + SSE stream + POST with timeout (contracts).
- `src/nav.ts` — `ROUTES` table, `navigate(route)` (string keys),
  `navigateToChat(tab)` builds the route dynamically (unknown list),
  `callNative(method, args)` native bridge stub (unknown list).
- `src/screens/ChatScreen.ts` — mount/unmount lifecycle, subscribes to the store.
- `src/screens/HistoryScreen.ts` — reads the store, `restoreSession`.
- `src/chat.test.ts` — test for `sendMessage` (test mapping).
- `src/index.ts` — entry, wires the screens.

The base state typechecks cleanly (`npx tsc --noEmit`) and lints cleanly
(`npx eslint src`), so tests can introduce a break via a diff and detect it.
