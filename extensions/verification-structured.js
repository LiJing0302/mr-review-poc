import { readFileSync } from 'node:fs';

// Applies only to the verifier process; Pi still controls its normal tool loop.
export default function structuredVerification(pi) {
  const schema = JSON.parse(readFileSync(new URL('./verification-schema.json', import.meta.url), 'utf8'));
  pi.on('before_provider_request', (event) => {
    if (!event.payload || typeof event.payload !== 'object' || Array.isArray(event.payload)) {
      throw new Error('Structured verification requires an OpenAI-compatible request payload');
    }
    if (Array.isArray(event.payload.input)) {
      return { ...event.payload, text: { ...event.payload.text, format: { type: 'json_schema', name: 'mr_review_verdicts', strict: true, schema } } };
    }
    return { ...event.payload, response_format: { type: 'json_schema', json_schema: { name: 'mr_review_verdicts', strict: true, schema } } };
  });
}
