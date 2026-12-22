'use strict';

/*
 * Revive pipeline helpers.
 *
 * Exposes window.RevivePipeline with:
 *   replay(events, handlers, intervalMs) -> cancel()
 *   pollJob(url, options)                -> Promise<job>
 *   escapeHtml(value)                    -> HTML-escaped string
 *   formatElapsed(ms)                    -> "123 ms" / "1.2 s"
 *   stageState(events)                   -> {stage: latestStatus}
 *   formatTime(seconds)                  -> "MM:SS"
 *   fidelityFromRules(rules)             -> 0..100, rounded to 1 decimal
 *   agentForStage(stage)                 -> display name, e.g. "Ingest Agent"
 */
(function (global) {
  var DEFAULT_INTERVAL_MS = 450;
  var MAX_EVENT_DELAY_MS = 1200;

  var STAGE_AGENTS = {
    ingest: 'Ingest Agent',
    ingestion: 'Ingest Agent',
    capture: 'Capture Agent',
    discover: 'Discovery Agent',
    discovery: 'Discovery Agent',
    scan: 'Scan Agent',
    parse: 'Parse Agent',
    parsing: 'Parse Agent',
    extract: 'Extraction Agent',
    extraction: 'Extraction Agent',
    classify: 'Classification Agent',
    classification: 'Classification Agent',
    segment: 'Segmentation Agent',
    segmentation: 'Segmentation Agent',
    analyze: 'Analysis Agent',
    analyse: 'Analysis Agent',
    analysis: 'Analysis Agent',
    plan: 'Planning Agent',
    planning: 'Planning Agent',
    transform: 'Transform Agent',
    repair: 'Repair Agent',
    restore: 'Restore Agent',
    rebuild: 'Rebuild Agent',
    generate: 'Generation Agent',
    generation: 'Generation Agent',
    synthesize: 'Synthesis Agent',
    synthesis: 'Synthesis Agent',
    render: 'Render Agent',
    compile: 'Compile Agent',
    validate: 'Validation Agent',
    validation: 'Validation Agent',
    verify: 'Verification Agent',
    verification: 'Verification Agent',
    fidelity: 'Fidelity Agent',
    evaluate: 'Evaluation Agent',
    evaluation: 'Evaluation Agent',
    review: 'Review Agent',
    test: 'Test Agent',
    testing: 'Test Agent',
    package: 'Packaging Agent',
    packaging: 'Packaging Agent',
    export: 'Export Agent',
    deploy: 'Deploy Agent',
    deployment: 'Deploy Agent',
    publish: 'Publish Agent',
    replay: 'Replay Agent',
    index: 'Indexing Agent',
    indexing: 'Indexing Agent',
    embed: 'Embedding Agent',
    embedding: 'Embedding Agent',
    monitor: 'Monitor Agent',
    complete: 'Completion Agent',
    done: 'Completion Agent'
  };

  function isFiniteNumber(value) {
    return typeof value === 'number' && Number.isFinite(value);
  }

  function normalizeInterval(intervalMs) {
    if (isFiniteNumber(intervalMs) && intervalMs >= 0) return intervalMs;
    return DEFAULT_INTERVAL_MS;
  }

  function delayForEvent(event, intervalMs) {
    var delay = null;
    if (event && typeof event === 'object') {
      if (isFiniteNumber(event.delay_ms)) delay = event.delay_ms;
      else if (isFiniteNumber(event.delayMs)) delay = event.delayMs;
    }
    if (delay === null) return intervalMs;
    if (delay < 0) return 0;
    return Math.min(delay, MAX_EVENT_DELAY_MS);
  }

  /*
   * Replay events one at a time on a setTimeout chain.
   *
   * Each event waits ev.delay_ms (capped at 1200ms) when present,
   * otherwise intervalMs (default 450ms), before handlers.onEvent(ev, index)
   * fires. handlers.onDone() fires once after the last event (also for an
   * empty list). The returned cancel function stops any pending event and
   * suppresses onDone; calling it more than once is harmless.
   */
  function replay(events, handlers, intervalMs) {
    var list = Array.isArray(events) ? events : [];
    var onEvent =
      handlers && typeof handlers.onEvent === 'function'
        ? handlers.onEvent
        : null;
    var onDone =
      handlers && typeof handlers.onDone === 'function' ? handlers.onDone : null;
    var interval = normalizeInterval(intervalMs);

    var index = 0;
    var timer = null;
    var cancelled = false;
    var finished = false;

    function schedule() {
      if (cancelled || finished) return;
      if (index >= list.length) {
        // Defer completion so an empty replay is still cancellable and
        // onDone never fires synchronously inside replay().
        timer = setTimeout(function () {
          timer = null;
          if (cancelled || finished) return;
          finished = true;
          if (onDone) onDone();
        }, 0);
        return;
      }
      var event = list[index];
      timer = setTimeout(function () {
        timer = null;
        if (cancelled || finished) return;
        var currentIndex = index;
        index += 1;
        if (onEvent) onEvent(event, currentIndex);
        // onEvent may have called cancel(); schedule() re-checks the flag.
        schedule();
      }, delayForEvent(event, interval));
    }

    schedule();

    return function cancel() {
      cancelled = true;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
    };
  }

  /* formatTime(83) -> "01:23". Minutes grow past 59 (3661 -> "61:01"). */
  function formatTime(seconds) {
    var total = Number(seconds);
    if (!Number.isFinite(total) || total < 0) total = 0;
    total = Math.floor(total);
    var minutes = Math.floor(total / 60);
    var secs = total % 60;
    return (
      String(minutes).padStart(2, '0') + ':' + String(secs).padStart(2, '0')
    );
  }

  function ruleScore(rule) {
    if (typeof rule === 'boolean') return rule ? 1 : 0;
    if (isFiniteNumber(rule)) {
      if (rule <= 0) return 0;
      if (rule >= 1) return 1;
      return rule;
    }

    var status = null;
    if (typeof rule === 'string') {
      status = rule;
    } else if (rule && typeof rule === 'object') {
      status =
        rule.status != null
          ? rule.status
          : rule.result != null
            ? rule.result
            : rule.state != null
              ? rule.state
              : rule.outcome != null
                ? rule.outcome
                : rule.verdict;
      if (typeof status === 'boolean' || isFiniteNumber(status)) {
        return ruleScore(status);
      }
    }
    if (typeof status !== 'string') return null;

    switch (status.trim().toLowerCase()) {
      case 'pass':
      case 'passed':
      case 'passing':
      case 'ok':
      case 'success':
      case 'succeeded':
      case 'complete':
      case 'completed':
        return 1;
      case 'pending':
      case 'partial':
      case 'warn':
      case 'warning':
      case 'running':
      case 'in_progress':
      case 'in-progress':
      case 'unknown':
        return 0.5;
      case 'fail':
      case 'failed':
      case 'failing':
      case 'error':
      case 'errored':
        return 0;
      default:
        return null;
    }
  }

  function ruleWeight(rule) {
    if (rule && typeof rule === 'object' && isFiniteNumber(rule.weight)) {
      return rule.weight > 0 ? rule.weight : 0;
    }
    return 1;
  }

  /*
   * Fidelity score from rule outcomes: pass = 1, pending = 0.5, fail = 0,
   * averaged (honouring a positive numeric `weight` when present) and
   * scaled to 0..100, rounded to 1 decimal place.
   *
   * Accepts an array of {status: 'pass'|'pending'|'fail'} objects (also
   * result/state/outcome/verdict keys, plain status strings, or booleans),
   * or a plain object whose values are any of those. Unrecognised entries
   * are ignored; no recognised rules scores 0.
   */
  function fidelityFromRules(rules) {
    var list;
    if (Array.isArray(rules)) list = rules;
    else if (rules && typeof rules === 'object') list = Object.values(rules);
    else list = [];

    var weightedScore = 0;
    var totalWeight = 0;
    for (var i = 0; i < list.length; i += 1) {
      var score = ruleScore(list[i]);
      if (score === null) continue;
      var weight = ruleWeight(list[i]);
      if (weight <= 0) continue;
      weightedScore += score * weight;
      totalWeight += weight;
    }
    if (totalWeight === 0) return 0;
    var percent = (weightedScore / totalWeight) * 100;
    return Math.round(percent * 10) / 10;
  }

  /* agentForStage('ingest') -> "Ingest Agent". Unknown stages title-case. */
  function agentForStage(stage) {
    if (typeof stage !== 'string') return 'Agent';
    var key = stage.trim().toLowerCase().replace(/[\s-]+/g, '_');
    if (!key) return 'Agent';
    if (Object.prototype.hasOwnProperty.call(STAGE_AGENTS, key)) {
      return STAGE_AGENTS[key];
    }
    var label = key
      .split('_')
      .filter(Boolean)
      .map(function (word) {
        return word.charAt(0).toUpperCase() + word.slice(1);
      })
      .join(' ');
    return label ? label + ' Agent' : 'Agent';
  }

  /* Same escaping as the UI's esc() helper in index.html. */
  function escapeHtml(value) {
    return String(value == null ? '' : value).replace(
      /[&<>"']/g,
      function (c) {
        return {
          '&': '&amp;',
          '<': '&lt;',
          '>': '&gt;',
          '"': '&quot;',
          "'": '&#39;'
        }[c];
      }
    );
  }

  /* formatElapsed(123) -> "123 ms"; formatElapsed(1200) -> "1.2 s". */
  function formatElapsed(ms) {
    var value = Number(ms);
    if (!Number.isFinite(value) || value < 0) value = 0;
    if (value < 1000) {
      var rounded = Math.round(value);
      if (rounded < 1000) return rounded + ' ms';
      value = rounded;
    }
    return (value / 1000).toFixed(1) + ' s';
  }

  /*
   * Latest status per stage: stageState([{stage:'ingest',status:'running'},
   * {stage:'ingest',status:'done'}]) -> {ingest: 'done'}.
   * Events without a stage or status are skipped.
   */
  function stageState(events) {
    var state = {};
    if (!Array.isArray(events)) return state;
    for (var i = 0; i < events.length; i += 1) {
      var event = events[i];
      if (!event || typeof event !== 'object') continue;
      if (typeof event.stage !== 'string' || !event.stage) continue;
      if (event.status == null) continue;
      state[event.stage] = event.status;
    }
    return state;
  }

  /*
   * Poll a job endpoint until it finishes.
   *
   * GETs `url` expecting JSON {status: 'running'|'done'|'error',
   * events: [...], result, error}. options:
   *   intervalMs (default 400)   delay between polls
   *   timeoutMs  (default 60000) overall deadline
   *   onUpdate(job)              called with the job on every poll
   *   fetchImpl                  fetch replacement (injected in tests)
   *
   * Resolves with the final job on 'done'. Rejects on 'error' status
   * (Error message from job.error, job attached as err.job), on timeout,
   * or after 2 tolerated transient failures (network error, non-OK
   * response, or unparseable body); a successful poll resets that count.
   * Unknown statuses keep polling until the deadline.
   */
  function pollJob(url, options) {
    var opts = options && typeof options === 'object' ? options : {};
    var intervalMs =
      isFiniteNumber(opts.intervalMs) && opts.intervalMs >= 0
        ? opts.intervalMs
        : 400;
    var timeoutMs =
      isFiniteNumber(opts.timeoutMs) && opts.timeoutMs >= 0
        ? opts.timeoutMs
        : 60000;
    var onUpdate = typeof opts.onUpdate === 'function' ? opts.onUpdate : null;
    var fetchImpl =
      typeof opts.fetchImpl === 'function'
        ? opts.fetchImpl
        : typeof fetch !== 'undefined'
          ? fetch
          : null;

    return new Promise(function (resolve, reject) {
      if (!fetchImpl) {
        reject(new Error('pollJob: no fetch implementation available'));
        return;
      }
      var deadline = Date.now() + timeoutMs;
      var failures = 0;

      function timedOut() {
        return Date.now() >= deadline;
      }

      function schedule() {
        var remaining = deadline - Date.now();
        if (remaining <= 0) {
          reject(
            new Error('pollJob: timed out after ' + timeoutMs + ' ms')
          );
          return;
        }
        setTimeout(poll, Math.min(intervalMs, remaining));
      }

      function handleFailure(err) {
        failures += 1;
        if (failures > 2) {
          reject(err instanceof Error ? err : new Error(String(err)));
          return;
        }
        if (timedOut()) {
          reject(
            new Error('pollJob: timed out after ' + timeoutMs + ' ms')
          );
          return;
        }
        schedule();
      }

      function poll() {
        if (timedOut()) {
          reject(
            new Error('pollJob: timed out after ' + timeoutMs + ' ms')
          );
          return;
        }
        var responsePromise;
        try {
          responsePromise = Promise.resolve(fetchImpl(url));
        } catch (err) {
          handleFailure(err);
          return;
        }
        responsePromise
          .then(function (response) {
            if (response && typeof response.json === 'function') {
              return response.json().then(
                function (job) {
                  return { response: response, job: job };
                },
                function (err) {
                  // Unparseable body: transient unless we can say more.
                  throw err;
                }
              );
            }
            // Tolerate a fetchImpl that resolves with the job directly.
            return { response: response, job: response };
          })
          .then(function (parsed) {
            var job = parsed.job;
            var hasStatus =
              job && typeof job === 'object' && typeof job.status === 'string';
            if (!hasStatus) {
              var status =
                parsed.response && parsed.response.status != null
                  ? ' (HTTP ' + parsed.response.status + ')'
                  : '';
              throw new Error('pollJob: invalid job response' + status);
            }
            failures = 0;
            if (onUpdate) {
              try {
                onUpdate(job);
              } catch (ignored) {
                // A broken UI callback must not kill polling.
              }
            }
            if (job.status === 'done') {
              resolve(job);
            } else if (job.status === 'error') {
              var err = new Error(
                job.error ? String(job.error) : 'Job failed'
              );
              err.job = job;
              reject(err);
            } else {
              schedule();
            }
          })
          .catch(handleFailure);
      }

      poll();
    });
  }

  var api = {
    replay: replay,
    pollJob: pollJob,
    escapeHtml: escapeHtml,
    formatElapsed: formatElapsed,
    stageState: stageState,
    formatTime: formatTime,
    fidelityFromRules: fidelityFromRules,
    agentForStage: agentForStage
  };

  global.RevivePipeline = api;

  // Allow the same file to be required under Node for tests.
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
})(typeof window !== 'undefined' ? window : globalThis);
