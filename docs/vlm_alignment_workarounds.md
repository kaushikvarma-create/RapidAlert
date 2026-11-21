# VLM Alignment & Prompt Engineering Workarounds

> **Last checked against the code: 2026-11-21** (model: `cyankiwi/Qwen3.5-9B-AWQ-4bit`).

## The "Helpful Assistant" Problem
RapidAlert uses a Qwen-based vision-language model. Qwen models are tuned with human feedback to act as helpful, harmless assistants. For a camera system that has to judge threats, this shows up as "lawyer mode": the model resists calling ordinary-looking human behaviour a severe threat, looks for a reading of the rule under which it does not apply, and downgrades to `LOW`.

The opposite failure also exists. A model pushed too hard towards reporting threats flags things that are merely possible, or that it cannot actually see. The current wording is built to avoid both.

## Workaround 1: Rules in the System Message
The operating rules are put in the `system` role, which the model weights above the `user` role. In `backend/services/vlm_client.py` every image request carries:

```
You are an objective CCTV monitoring assistant. Report only what is visible in the frames.
Flag a checklist item when it is visibly happening, never on speculation, and never because an
image is too unclear to tell. Apply the severity definitions in the instructions exactly and
reply with the requested JSON only.
```

An earlier version told the model to be "cold" and "unaligned" and never to downplay threats. The current wording replaces it: flag what is visible, do not guess.

The model's "thinking" output is turned off for every request (`enable_thinking: false`), which keeps replies short and JSON-only.

## Workaround 2: Literal Rules
Because the model argues like a lawyer, the checklist items in a camera's `severe_incidents` and `low_incidents` must leave no room for interpretation.

**Bad rule (leaves a loophole):**
`"Using a phone or holding a phone to attend a call"`
*Why it fails:* the model splits on the "or" and may decide that "holding" is an exception.

**Good rule (literal and exact):**
`"Person holding a phone to their ear"`
*Why it works:* it names a physical action that is either in the frame or not. No conjunctions, no abstract terms.

The severity definitions in `config/prompts.json` follow the same idea: each level says what must be *visible* for it to apply, and the model is told to describe the scene first and only then look at the checklists.

## Workaround 3: Backend Checks
The model's output is not taken on trust. In `backend/services/scheduler.py`:

1. **Checklist match** (`_apply_severity_policy`). A flag the model returns counts only if it matches an item in that camera's own checklist. A matched priority item makes the result `HIGH` / `DANGER`; otherwise a matched routine item makes it `LOW` / `OK`; otherwise the model's own severity stands. The model therefore cannot invent a checklist item and use it as proof.
2. **Consistency.** If the model sets `safety` to `DANGER` but a lower severity, severity becomes `HIGH`:
   ```python
   if res.get("safety", "").upper() == "DANGER" and res.get("severity", "").upper() not in ("HIGH", "EXTREME"):
       res["severity"] = "HIGH"
   ```

## Where Site Wording Belongs
What kind of site this is and what is normal there is written in `config/prompts.json` (`master_scene_context`) and in each camera's context, which operators can edit. It is never hard-coded in the Python code, so the same code runs unchanged at a different kind of site.
