import { readFileSync } from 'node:fs';

// Shared request adapter for the planner and legacy no-tools formatter.
export default function structuredExploration(pi) {
  const schema = JSON.parse(readFileSync(process.env.MR_EXPLORATION_SCHEMA || new URL('./exploration-schema.json', import.meta.url), 'utf8'));
  const name = process.env.MR_EXPLORATION_SCHEMA_NAME || 'mr_review_exploration';
  pi.on('before_provider_request', (event) => {
    if (!event.payload || typeof event.payload !== 'object' || Array.isArray(event.payload)) {
      throw new Error('Structured exploration requires an OpenAI-compatible request payload');
    }
    if (Array.isArray(event.payload.input)) {
      return { ...event.payload, text: { ...event.payload.text, format: { type: 'json_schema', name, strict: true, schema } } };
    }
    return { ...event.payload, response_format: { type: 'json_schema', json_schema: { name, strict: true, schema } } };
  });
}
