/* Full-pipeline driver: one click place → review → route → DRC.
 *
 * Server side (ui/handlers/pipeline.py): the placement phase runs the
 * canonical engine chain (placement.chain — the same presets the headless
 * place_board script imports) on a model snapshot and publishes ONE
 * reviewable proposal through STATE's existing preview/accept machinery;
 * /api/pipeline/continue accepts it and starts the standard routing job
 * (all unprotected nets, model order, recovery on); DRC is the existing
 * endpoint. The review gate is the banner below the top bar.
 *
 * Globals only (no modules); load after app-placement.js so setRouteBusy,
 * runDrc, awaitJob, commitVersion, toast, postJSON are all defined.
 */

let pipelineJobId = null;
let pipelineRunning = false;
let pipelineCancelWanted = false;

function pipelineStatus(text) {
  const s = el("pipeline-status");
  if (s) s.textContent = text || "";
}

function pipelineBannerShow(text, actions) {
  const b = el("pipeline-banner");
  const t = el("pipeline-banner-text");
  const a = el("pipeline-banner-actions");
  if (!b || !t || !a) return;
  t.textContent = text;
  a.textContent = "";
  for (const act of actions || []) {
    const btn = document.createElement("button");
    btn.textContent = act.label;
    btn.title = act.title || act.label;
    if (act.primary) btn.className = "primary";
    btn.addEventListener("click", act.fn);
    a.appendChild(btn);
  }
  b.hidden = false;
}

function pipelineBannerHide() {
  const b = el("pipeline-banner");
  if (b) b.hidden = true;
  pipelineStatus("");
}

// Manual placement buttons must not fight the chain's snapshot: gate them
// for the duration, restoring each button's own disabled state after.
function pipelineGatePlacement(on) {
  const ids = ["step-selected-btn", "run-selected-btn", "refresh-forces-btn",
               "accept-btn"];
  for (const id of ids) {
    const b = el(id);
    if (!b) continue;
    if (on) {
      b.dataset.pipelineWasDisabled = b.disabled ? "1" : "0";
      b.disabled = true;
    } else if (b.dataset.pipelineWasDisabled !== undefined) {
      b.disabled = b.dataset.pipelineWasDisabled === "1";
      delete b.dataset.pipelineWasDisabled;
    }
  }
}

function pipelineSetRunning(on) {
  pipelineRunning = on;
  const b = el("pipeline-btn");
  if (b) b.disabled = on;
  pipelineGatePlacement(on);
}

function pipelineCancelBtn() {
  return { label: "Cancel", title: "Cancel the running pipeline job",
           fn: pipelineCancel };
}

async function pipelineCancel() {
  pipelineCancelWanted = true;
  if (pipelineJobId) {
    try {
      await postJSON(`/api/routing/jobs/${pipelineJobId}/cancel`, {});
    } catch { /* job may have finished between poll and click */ }
  }
  pipelineBannerShow("Cancelling pipeline…", []);
}

async function pipelineClear() {
  try {
    await postJSON("/api/placement/clear", {});
  } catch (err) {
    toast(`Clear failed: ${err.message || err}`, false);
    return;
  }
  pipelineBannerHide();
  toast("Placement proposal cleared", true);
}

async function pipelineRun() {
  if (pipelineRunning) return;
  pipelineCancelWanted = false;
  pipelineSetRunning(true);
  setRouteBusy(true);
  pipelineBannerShow("Placement chain: place → legalize → tidy…",
                     [pipelineCancelBtn()]);
  try {
    const res = await postJSON("/api/pipeline/run", {});
    pipelineJobId = res.job_id;
    const { result, userCancelled } = await awaitJob(res.job_id, {
      onTick: (job) => {
        const p = job.progress || {};
        const stage = p.stage === "queued" ? "starting" : p.stage;
        const secs = Math.round(p.elapsed_s || 0);
        pipelineStatus(`${stage} ${secs}s`);
        pipelineBannerShow(`Placement chain: ${stage} (${secs}s)…`,
                           [pipelineCancelBtn()]);
      },
      shouldCancel: () => pipelineCancelWanted,
      failedMessage: "pipeline placement failed",
    });
    if (userCancelled || !result) {
      pipelineBannerShow("Pipeline: placement cancelled.",
                         [{ label: "Close", fn: pipelineBannerHide }]);
      return;
    }
    if (result.proposal_published) {
      const legal = result.legal ? "legal" : "ILLEGAL — review before routing";
      pipelineBannerShow(
        `Placement ready — ${result.moved} parts moved · ${legal} · ` +
        `overlaps ${result.overlaps} · walls ${result.walls} · ${result.wall_s}s`,
        [
          { label: "Approve & Route", primary: true,
            title: "Commit the placement and route all unprotected nets",
            fn: pipelineContinue },
          { label: "Clear",
            title: "Discard the proposal and stop the pipeline",
            fn: pipelineClear },
        ]);
      toast("Pipeline: review the placement proposal, then Approve & Route",
            true);
    } else {
      // Chain moved nothing — the board is already placed; route at once.
      toast("Pipeline: board already placed — routing", true);
      await pipelineRoutePhase();
    }
  } catch (err) {
    pipelineBannerShow(`Pipeline failed: ${err.message || err}`,
                       [{ label: "Close", fn: pipelineBannerHide }]);
  } finally {
    pipelineJobId = null;
    pipelineSetRunning(false);
    setRouteBusy(false);
  }
}

// Guarded entry for the banner button (a run may already hold the busy
// refs when the no-movement path calls the phase directly).
async function pipelineContinue() {
  if (pipelineRunning) return;
  await pipelineRoutePhase();
}

async function pipelineRoutePhase() {
  pipelineCancelWanted = false;
  pipelineSetRunning(true);
  setRouteBusy(true);
  pipelineBannerShow("Routing unprotected nets (recovery on)…",
                     [pipelineCancelBtn()]);
  try {
    const res = await postJSON("/api/pipeline/continue", {});
    pipelineJobId = res.job_id;
    const { result, userCancelled, timedOut } = await awaitJob(res.job_id, {
      onTick: (job) => {
        const p = job.progress || {};
        const stage = p.stage === "queued" ? "starting" : (p.stage || "route");
        const netTxt = p.net ? ` · ${p.net}` : "";
        const secs = Math.round(p.elapsed_s || 0);
        pipelineStatus(`${stage}${netTxt} ${secs}s`);
        pipelineBannerShow(
          `Routing ${res.nets} nets (${stage}${netTxt}, ${secs}s)…`,
          [pipelineCancelBtn()]);
      },
      shouldCancel: () => pipelineCancelWanted,
      failedMessage: "pipeline routing failed",
    });
    if (userCancelled) {
      pipelineBannerShow("Pipeline: routing cancelled.",
                         [{ label: "Close", fn: pipelineBannerHide }]);
      return;
    }
    if (!result) {
      pipelineBannerShow("Pipeline: routing job stopped early; partial copper kept.",
                         [{ label: "Close", fn: pipelineBannerHide }]);
      return;
    }
    await commitVersion(result);
    pipelineBannerShow("Running DRC…", []);
    pipelineStatus("drc");
    await runDrc(); // own errors + drc-info text; overlay markers ride along
    const drcTxt = (el("drc-info") || {}).textContent || "";
    const routed = result.nets_routed || 0;
    const failed = result.nets_failed || 0;
    pipelineBannerShow(
      `Pipeline complete — ${routed}/${routed + failed} nets routed · ` +
      `${drcTxt} · Download ready`,
      [{ label: "Close", fn: pipelineBannerHide }]);
    toast("Pipeline complete — board routed, DRC run", true);
  } catch (err) {
    pipelineBannerShow(`Pipeline failed: ${err.message || err}`,
                       [{ label: "Close", fn: pipelineBannerHide }]);
  } finally {
    pipelineJobId = null;
    pipelineSetRunning(false);
    setRouteBusy(false);
  }
}

// A page reload restores the review gate from the server's last chain
// summary (STATE's proposal survived as long as the server did).
async function pipelineRestore() {
  try {
    const st = await apiJson("/api/pipeline/status");
    if (st.proposal_pending && st.chain && st.chain.proposal_published) {
      const c = st.chain;
      pipelineBannerShow(
        `Pipeline (previous run): ${c.moved} parts moved · ` +
        `${c.legal ? "legal" : "ILLEGAL"} · overlaps ${c.overlaps} · ` +
        `walls ${c.walls}`,
        [
          { label: "Approve & Route", primary: true,
            title: "Commit the placement and route all unprotected nets",
            fn: pipelineContinue },
          { label: "Clear",
            title: "Discard the proposal and stop the pipeline",
            fn: pipelineClear },
        ]);
    }
  } catch { /* endpoint absent (old server) or no board — stay quiet */ }
}

const pipelineBtnEl = el("pipeline-btn");
if (pipelineBtnEl) pipelineBtnEl.addEventListener("click", pipelineRun);
pipelineRestore();