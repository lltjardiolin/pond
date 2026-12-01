// Release 3.10 Task 12: an agent's deliveries for its page (the Files tab and the Talk box share them).
import { useCallback, useEffect, useState } from "react";
import { errorText, pondApi, type Delivery, type DriveState } from "./api";
import { deliveriesMoving } from "./studioText";

const POLL_MS = 4000;

/** The agent's deliveries and the viewer's Drive, read again every few seconds while one is saving (or about to).
 * `reload`: read them now (after a tap, or when a Talk turn ends). */
export function useDeliveries(agentId: string, enabled: boolean) {
  const [items, setItems] = useState<Delivery[] | null>(null);
  const [drive, setDrive] = useState<DriveState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const reload = useCallback(async () => {
    try {
      const r = await pondApi.deliveries(agentId);
      setItems(r.deliveries);
      setDrive(r.drive);
      setError(null);
    } catch (e) {
      setError(errorText(e, "Couldn't read the files it handed over."));
    }
  }, [agentId]);
  useEffect(() => { if (enabled) void reload(); }, [enabled, reload]);
  const moving = !!items && deliveriesMoving(items, drive);
  useEffect(() => {
    if (!enabled || !moving) return;
    const t = window.setInterval(() => { if (!document.hidden) void reload(); }, POLL_MS);
    return () => window.clearInterval(t);
  }, [enabled, moving, reload]);
  return { items, drive, error, reload };
}

