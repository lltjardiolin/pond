// Release 3.4: the owner's "My ventures" filter (spec 18.4). It only hides; a member's ventures are their boundary.
import { useEffect, useState } from "react";
import { api, ApiError, type MyVentures, type Venture } from "./api";

/** The signed-in person's ventures (titles) and, for an owner, how many active ventures there are in all. */
export function useMyVentures(isOwner: boolean): { titles: string[]; total: number } {
  const [titles, setTitles] = useState<string[]>([]);
  const [total, setTotal] = useState(0);
  useEffect(() => {
    api.get<MyVentures>("/api/v2/people/me/ventures").then((r) => setTitles(r.ventures.map((v) => v.title))).catch(() => { /* no line */ });
    if (isOwner) api.get<{ ventures: Venture[] }>("/api/v2/ventures").then((r) => setTotal(r.ventures.length)).catch(() => { /* no count */ });
  }, [isOwner]);
  return { titles, total };
}

/** Whether an error is a member's venture boundary (403 "not in your ventures"). */
export const isDenied = (e: unknown) => e instanceof ApiError && e.status === 403;
