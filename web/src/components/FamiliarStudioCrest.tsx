import crest from "@/assets/familiar-studio-crest.png";

/**
 * Heraldic raven crest from `design-source/familiar-studio-crest-master.png`
 * (same source as the PR #10 app icons). Used as the empty-session welcome
 * illustration and as BrandLogo's default hero fallback.
 */
export function FamiliarStudioCrest({
  className,
  alt = "Familiar Studio",
}: {
  className?: string;
  alt?: string;
}) {
  return (
    <img
      src={crest}
      alt={alt}
      data-testid="familiar-studio-crest"
      className={className}
      draggable={false}
    />
  );
}
