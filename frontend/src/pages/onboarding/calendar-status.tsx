/** Whether the user's Google Calendar works, and the badge that says so in Settings and the setup steps. */
import { Pill } from "./ui";

/** "disconnected": it was connected, but Google no longer accepts the sign-in. */
export type CalendarStatus = "none" | "checking" | "connected" | "disconnected";

export const CalendarStatusPill = ({ status, waiting }: { status: CalendarStatus; waiting: boolean }) => {
  if (waiting) return <Pill>Waiting for Google</Pill>;
  if (status === "checking") return <Pill>Checking</Pill>;
  if (status === "connected") return <Pill tone="green">Connected</Pill>;
  return <Pill tone="amber">{status === "disconnected" ? "Disconnected" : "Not connected"}</Pill>;
};
