// Applied to each Pi request in a run when the provider/model is supported.
export default function thinkingMode(pi) {
  pi.on('before_provider_request', (event) => {
    const mode = process.env.MR_REVIEW_THINKING;
    if (mode === undefined) return;
    if (mode !== 'on' && mode !== 'off') throw new Error('Invalid review thinking mode');
    if (!event.payload || typeof event.payload !== 'object' || Array.isArray(event.payload) || !Array.isArray(event.payload.messages)) {
      throw new Error('Thinking control requires a chat-completions request');
    }
    return { ...event.payload, enable_thinking: mode === 'on' };
  });
}
