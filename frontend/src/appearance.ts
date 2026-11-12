// Appearance per device: follow the device (default), or pin Dark or Light. public/theme-init.js applies the stored
// choice before the first paint; this module changes it from Settings. Keep the key and colours in step with it.
import { readDevice, writeDevice } from "./personal";

export type Appearance = "device" | "dark" | "light";
export const APPEARANCE_KEY = "uacc-appearance";
/** The browser bar colour of each mode: the page background (--bg). */
const BAR = { dark: "#121b27", light: "#edf1f5" } as const;

export function getAppearance(): Appearance {
  const v = readDevice(APPEARANCE_KEY);
  return v === "dark" || v === "light" ? v : "device";
}

export function applyAppearance(a: Appearance) {
  const root = document.documentElement;
  if (a === "device") root.removeAttribute("data-theme"); else root.setAttribute("data-theme", a);
  document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]').forEach((m) => {
    const own = m.dataset.mode === "light" ? "light" : "dark";
    m.content = BAR[a === "device" ? own : a];
  });
}

export function setAppearance(a: Appearance) {
  writeDevice(APPEARANCE_KEY, a === "device" ? null : a);
  applyAppearance(a);
}
