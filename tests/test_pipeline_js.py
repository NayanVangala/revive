"""Tests for web/pipeline.js helpers (pollJob, escapeHtml, formatElapsed,
stageState), run through Node. Skipped when node is not on PATH."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIPELINE_JS = ROOT / "web" / "pipeline.js"
NODE = shutil.which("node")


def run_node(script):
    """Run a Node script; return parsed JSON from its last stdout line."""
    proc = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"node exited {proc.returncode}\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


@unittest.skipUnless(NODE, "node not available")
class PipelineJsTest(unittest.TestCase):
    def test_node_check_syntax(self):
        proc = subprocess.run(
            [NODE, "--check", str(PIPELINE_JS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_escape_html(self):
        result = run_node(
            f"""
            const p = require({json.dumps(str(PIPELINE_JS))});
            console.log(JSON.stringify([
              p.escapeHtml('<a href="x">Tom & Jerry\\'s</a>'),
              p.escapeHtml(null),
              p.escapeHtml(undefined),
              p.escapeHtml(42),
              p.escapeHtml('plain'),
            ]));
            """
        )
        self.assertEqual(
            result,
            [
                "&lt;a href=&quot;x&quot;&gt;Tom &amp; Jerry&#39;s&lt;/a&gt;",
                "",
                "",
                "42",
                "plain",
            ],
        )

    def test_format_elapsed(self):
        result = run_node(
            f"""
            const p = require({json.dumps(str(PIPELINE_JS))});
            console.log(JSON.stringify(
              [0, 123, 999, 1000, 1200, 60500, -5, NaN].map(p.formatElapsed)
            ));
            """
        )
        self.assertEqual(
            result,
            ["0 ms", "123 ms", "999 ms", "1.0 s", "1.2 s", "60.5 s", "0 ms", "0 ms"],
        )

    def test_stage_state_latest_wins(self):
        result = run_node(
            f"""
            const p = require({json.dumps(str(PIPELINE_JS))});
            console.log(JSON.stringify([
              p.stageState([
                {{stage: 'ingest', status: 'running'}},
                {{stage: 'spec', status: 'pending'}},
                {{stage: 'ingest', status: 'done'}},
                {{status: 'done'}},
                {{stage: 'build'}},
                null,
              ]),
              p.stageState([]),
              p.stageState(null),
            ]));
            """
        )
        self.assertEqual(
            result,
            [{"ingest": "done", "spec": "pending"}, {}, {}],
        )

    def test_poll_job_resolves_done_and_reports_updates(self):
        result = run_node(
            f"""
            const p = require({json.dumps(str(PIPELINE_JS))});
            const jobs = [
              {{status: 'running', events: [{{stage: 'ingest', status: 'running'}}]}},
              {{status: 'running', events: []}},
              {{status: 'done', events: [], result: {{fidelity: 91.5}}}},
            ];
            let calls = 0;
            const updates = [];
            const fetchImpl = (url) => {{
              calls += 1;
              if (url !== '/api/jobs/1') throw new Error('bad url ' + url);
              const job = jobs[Math.min(calls - 1, jobs.length - 1)];
              return Promise.resolve({{ok: true, status: 200, json: async () => job}});
            }};
            p.pollJob('/api/jobs/1', {{
              intervalMs: 1,
              timeoutMs: 5000,
              fetchImpl,
              onUpdate: (job) => updates.push(job.status),
            }}).then(
              (job) => console.log(JSON.stringify({{job, calls, updates}})),
              (err) => {{ console.error(err); process.exit(1); }}
            );
            """
        )
        self.assertEqual(result["calls"], 3)
        self.assertEqual(result["updates"], ["running", "running", "done"])
        self.assertEqual(result["job"]["status"], "done")
        self.assertEqual(result["job"]["result"], {"fidelity": 91.5})

    def test_poll_job_rejects_on_error_status(self):
        result = run_node(
            f"""
            const p = require({json.dumps(str(PIPELINE_JS))});
            const fetchImpl = () => Promise.resolve({{
              ok: true,
              status: 200,
              json: async () => ({{status: 'error', events: [], error: 'boom'}}),
            }});
            p.pollJob('/api/jobs/2', {{intervalMs: 1, timeoutMs: 5000, fetchImpl}}).then(
              () => {{ console.error('should have rejected'); process.exit(1); }},
              (err) => console.log(JSON.stringify({{
                message: err.message,
                jobStatus: err.job && err.job.status,
              }}))
            );
            """
        )
        self.assertEqual(result, {"message": "boom", "jobStatus": "error"})

    def test_poll_job_tolerates_two_transient_failures(self):
        result = run_node(
            f"""
            const p = require({json.dumps(str(PIPELINE_JS))});
            let calls = 0;
            const fetchImpl = () => {{
              calls += 1;
              if (calls <= 2) return Promise.reject(new Error('network down'));
              return Promise.resolve({{
                ok: true,
                status: 200,
                json: async () => ({{status: 'done', events: [], result: 'ok'}}),
              }});
            }};
            p.pollJob('/api/jobs/3', {{intervalMs: 1, timeoutMs: 5000, fetchImpl}}).then(
              (job) => console.log(JSON.stringify({{status: job.status, calls}})),
              (err) => {{ console.error(err); process.exit(1); }}
            );
            """
        )
        self.assertEqual(result, {"status": "done", "calls": 3})

    def test_poll_job_rejects_after_retries_and_on_timeout(self):
        result = run_node(
            f"""
            const p = require({json.dumps(str(PIPELINE_JS))});
            let calls = 0;
            const failing = () => {{
              calls += 1;
              return Promise.reject(new Error('network down'));
            }};
            const running = () => Promise.resolve({{
              ok: true,
              status: 200,
              json: async () => ({{status: 'running', events: []}}),
            }});
            (async () => {{
              const out = {{}};
              try {{
                await p.pollJob('/api/jobs/4', {{
                  intervalMs: 1, timeoutMs: 5000, fetchImpl: failing,
                }});
                out.network = 'resolved';
              }} catch (err) {{
                out.network = err.message;
                out.networkCalls = calls;
              }}
              try {{
                await p.pollJob('/api/jobs/5', {{
                  intervalMs: 5, timeoutMs: 30, fetchImpl: running,
                }});
                out.timeout = 'resolved';
              }} catch (err) {{
                out.timeout = err.message;
              }}
              console.log(JSON.stringify(out));
            }})().catch((err) => {{ console.error(err); process.exit(1); }});
            """
        )
        self.assertEqual(result["network"], "network down")
        self.assertEqual(result["networkCalls"], 3)  # initial + 2 tolerated
        self.assertIn("timed out", result["timeout"])


if __name__ == "__main__":
    unittest.main()
