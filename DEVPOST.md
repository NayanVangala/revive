# Revive

Revive rebuilds lost arcade games from gameplay footage, verifies every rule in code, and makes them playable again.

Live: https://revive-qdxg.onrender.com
Code: https://github.com/NayanVangala/revive

## Inspiration

Thousands of 2D arcade games are effectively lost. The source code is gone, the cabinets are dead, and for a lot of them the only surviving record is gameplay footage on YouTube. We saw a project at the Gemini 4 Argon hackathon that tried to resurrect one lost game from its footage, and we kept thinking about the gap in it: an AI can watch footage and guess the rules, but a guess is not a revival. Nobody was checking the rebuild against the original, rule by rule. We built Revive as the platform version of that idea, with verification as the core product, not an afterthought. If the footage is the only source of truth left, then every rule in the rebuild should be traceable to a moment in that footage, and provable.

## What it does

You give Revive gameplay footage, either a YouTube link or a video you own and upload. A pipeline of agents goes to work: ingest pulls the metadata and transcript, frames are extracted from the video, a spec agent writes a timestamped spec of the game (movement, scoring, enemies, win and lose conditions, each rule cited to the second it appears on screen), and a builder composes a playable browser game from 15 proven mechanics modules instead of generating freeform code. Then the part we care about most: deterministic bots play the rebuild and a verifier checks every spec rule in code, producing a fidelity score, the percentage of the original game's rules that provably check out. Anything that fails is named, not hidden. You can play the revival in the browser, open a multiplayer room over websockets and play with friends, remix exactly one rule and replay it, and save, export, and import your revivals under your own account.

## How we built it

Revive is a Python standard library backend with a plain HTML, CSS, and JavaScript frontend, no build step, styled in a blueprint systems aesthetic. The pipeline runs ingest, frames, spec, mechanics, build, playtest, judge, and fix as separate stages with a live agent dock in the UI. Video uploads are analyzed with ffmpeg frame extraction plus palette, brightness, and motion analysis done in code. The spec can come from Claude Haiku vision when an API key is configured, and falls back to a deterministic parser so the whole flow runs with no key at all. Games are composed from a validated mechanics DSL of 15 modules (collect, avoid, chase, shoot, jump, race, snake growth, timer, lives, combo, powerup, patrol, hazards, keys and doors, boss), clamped and validated, never eval'd AI code. Multiplayer rooms run on a hand-rolled RFC 6455 websocket server with a polling fallback, matchmaking, presence, and server-side anti-cheat. Accounts use PBKDF2 password hashing, hashed session tokens, password reset and email verification, all persisted in SQLite. The whole thing is covered by 371 automated tests, ships as a Docker image, and is live on Render.

## Challenges we ran into

The hardest problem was trust. A language model will happily invent mechanics that were never in the footage, so we had to design against our own AI: specs carry source and confidence per rule, the builder can only compose from the fixed module set, and anything outside the modules fails by name instead of being improvised. Verification had to be deterministic, which meant writing a Python simulation that mirrors the browser mechanics engine exactly, same seeds, same outcomes, so a fidelity score means the same thing on every run. The websocket server was another fight, a full RFC 6455 implementation in the standard library with per-player secrets, and our own security QA wave caught real bugs in it: player secrets leaking into URLs, queue entries that could be spoofed, and uploads reusable across accounts. All of those got fixed and covered by tests. Finally, deployment: free-tier infrastructure kept expiring under us, including a database that died mid-launch, which taught us to verify the live service end to end instead of trusting a green deploy checkmark.

## Accomplishments that we're proud of

The full loop works end to end, footage in, playable verified game out, and it is live in production, not a local demo. 371 tests pass. The fidelity system is real: rules are cited to timestamps, checked by deterministic bots, and failures are reported honestly, including in our own demo video, where the captured run scores 85.71 percent and ends in a game over. We are proud that the app degrades honestly too. With no API key it still runs the complete pipeline in a deterministic mode and labels its demo catalog as fictional instead of pretending. And the security pass was not theater: an adversarial QA swarm found high-severity issues in our own code and we fixed every one before shipping.

## What we learned

AI proposes, the simulator decides. That split is the whole lesson. Generative models are great at reading footage and drafting a spec, and genuinely bad at being trusted, so every creative step needs a deterministic check behind it. We also learned that composing from a small set of proven modules beats freeform code generation for reliability, that a fidelity score changes how you build because you can watch regressions happen, and that verification is a feature users understand instantly: "5 of 7 rules check out" says more than any demo script. On the engineering side, building a websocket server and an anti-cheat layer from scratch taught us more about protocols and trust boundaries than any framework would have.

## What's next for Revive

First, wiring the live vision path in production so specs come from Claude watching the frames on the hosted version, with the deterministic mode kept as the fallback. Then a bigger mechanics library, more templates beyond arena, platformer, racer, and snake, and support for longer footage with multi-video specs for games documented across several uploads. We want public revival pages with shareable fidelity reports, so a revival carries its proof with it, ranked catalogs where games compete on verified fidelity, and real email delivery for account flows. The long-term goal is a preservation archive: every lost game that exists only as footage gets a playable, verified entry before the footage itself disappears.
