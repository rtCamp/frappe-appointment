/** A person's profile picture in a circle, or their initial when they have none or it doesn't load. */
import { Avatar, AvatarFallback, AvatarImage } from "@/components/avatar";
import { cn } from "@/lib/utils";
import { GroupPerson } from "./api";

const TINTS = [
  "bg-surface-blue-2 text-ink-blue-7",
  "bg-surface-green-2 text-ink-green-7",
  "bg-surface-amber-2 text-ink-amber-7",
  "bg-surface-gray-3 text-ink-gray-7",
];

/** A stable tint per person, so the same person looks the same everywhere. */
const tintFor = (user: string) => {
  let sum = 0;
  for (let i = 0; i < user.length; i++) {
    sum += user.charCodeAt(i);
  }
  return TINTS[sum % TINTS.length];
};

export const PersonAvatar = ({
  person,
  size = "md",
  ring,
}: {
  person: Pick<GroupPerson, "user" | "full_name" | "user_image">;
  size?: "sm" | "md";
  ring?: boolean;
}) => (
  <Avatar
    title={person.full_name}
    aria-hidden="true"
    className={cn(
      "box-border",
      size === "sm" ? "w-[22px] h-[22px] text-[11px]" : "w-7 h-7 text-es-xs",
      ring && "border-2 border-surface-base -ml-1.5 first:ml-0"
    )}
  >
    {/* White behind it, so a dark picture with a transparent background shows in dark mode. */}
    <AvatarImage src={person.user_image ?? undefined} alt="" className="bg-white" />
    <AvatarFallback className={cn("font-medium", tintFor(person.user))}>
      {(person.full_name || person.user)[0]?.toUpperCase()}
    </AvatarFallback>
  </Avatar>
);
