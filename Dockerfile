# review-4 (Phase 4) image.
# python:3.12-slim + node; codegraph, typescript, eslint, ast-grep.
#
# The model gateway/credentials are NOT baked in: pass them at runtime
# via environment (see examples/models.json for the config shape).
# Run with the repo mounted read-only, e.g.:
#   docker run --rm -v <repo>:/repo:ro -v <out>:/out \
#     -e HAIER_MODEL_API_KEY=... review4 \
#     run --repo /repo --base <sha> --head <sha> \
#         --provider <p> --model <m> --output-dir /out
#
# NOTE: no docker in the dev sandbox, so this file is NOT build-verified
# here (docker: command not found). The npm install line was verified
# separately (same package set installs cleanly, see below). Verify on
# the server with `docker build -t review4 .` before first use.
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      nodejs npm git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Node tools, pinned to the versions the repo already uses/verifies
# (tiny_repo: codegraph ^1.6.2, typescript ^5.9.0, eslint ^9.0.0,
#  root package.json: @ast-grep/cli ^0.51.1).
RUN npm install -g \
      @colbymchenry/codegraph@1.6.2 \
      typescript@5.9.3 \
      eslint@9 \
      @ast-grep/cli@0.51.2

WORKDIR /app
COPY review4/ ./review4/
COPY runtime.py planner_input.py ./
COPY tests/fixtures/mr_5174_review_cases.json ./tests/fixtures/mr_5174_review_cases.json
COPY examples/ ./examples/
COPY IMPLEMENTATION.md README.md ./

ENTRYPOINT ["python3", "-m", "review4.run"]
CMD ["run", "--help"]
