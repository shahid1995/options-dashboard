// =============================================================================
// StrikeNova Public Site — Shared SEO metadata builders
// =============================================================================
// Centralises the Open Graph and Twitter fields so the public layout
// (homepage) and every public child route emit page-specific previews without
// inventing a canonical domain, metadataBase or OG image.
// =============================================================================

export const PUBLIC_SITE_NAME = "StrikeNova";

export function buildOpenGraph({ title, description }) {
  return {
    type: "website",
    siteName: PUBLIC_SITE_NAME,
    locale: "en_IN",
    title,
    description,
  };
}

export function buildTwitter({ title, description }) {
  return {
    card: "summary",
    title,
    description,
  };
}

export function publicPageMetadata({ title, description }) {
  return {
    title,
    description,
    openGraph: buildOpenGraph({ title, description }),
    twitter: buildTwitter({ title, description }),
  };
}
