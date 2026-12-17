import { useCallback, useEffect, useRef, useState } from "react";
import { desktopIpc, type StudioTrainingObjective, type VramEstimateResult, type VramSession } from "../desktopIpc";

type EstimateRequest = Parameters<typeof desktopIpc.studioEstimateVram>[0] & {
  objective: StudioTrainingObjective;
};

type Snapshot = { key: string; pending: boolean; result?: VramEstimateResult };

export function useVramEstimate(payload: EstimateRequest, valid: boolean, session?: VramSession) {
  const { objective, targetFamily } = payload;
  const supportsObjective = session?.objective === true;
  const supported = Boolean(session) && (objective === "sft"
    || (supportsObjective && targetFamily === "text_causal" && (objective === "dpo" || objective === "orpo")));
  const enabled = valid && supported;
  const key = JSON.stringify([session?.id, supportsObjective, payload]);
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const generation = useRef(0);
  const previousObjective = useRef(objective);

  // Invalidate on any input change or unmount. Comparing the key alone cannot
  // distinguish an old SFT response after a quick SFT -> DPO -> SFT switch.
  useEffect(() => {
    setSnapshot(undefined);
    return () => { generation.current += 1; };
  }, [enabled, key]);

  const estimateVram = useCallback(async () => {
    if (!enabled) return;
    const id = ++generation.current;
    setSnapshot({ key, pending: true });
    try {
      const { objective: _objective, ...legacy } = payload;
      const result = await desktopIpc.studioEstimateVram(supportsObjective ? payload : legacy);
      if (generation.current === id) setSnapshot({ key, pending: false, result });
    } catch {
      if (generation.current === id) setSnapshot({ key, pending: false });
    }
  }, [enabled, key, payload, supportsObjective]);

  // Preserve the initial manual Estimate action. Only a change in the
  // effective objective triggers an automatic request, once inputs are valid.
  useEffect(() => {
    if (!enabled || previousObjective.current === objective) return;
    previousObjective.current = objective;
    void estimateVram();
  }, [enabled, objective, estimateVram]);

  const current = enabled && snapshot?.key === key ? snapshot : undefined;
  return { supported, canEstimate: enabled, estimate: current?.result, estimatingVram: current?.pending ?? false, estimateVram };
}
