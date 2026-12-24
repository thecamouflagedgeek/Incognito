interface BrandLogoProps {
  light?: boolean;
  compact?: boolean;
}

export function BrandLogo({ light = false, compact = false }: BrandLogoProps) {
  const asset = compact ? 'mark.png' : 'wordmark.png';
  return (
    <img
      src={`${import.meta.env.BASE_URL}branding/${asset}`}
      alt="INCOGNITO"
      className={`block object-contain ${compact ? 'h-9 w-8' : 'h-11 w-28'} ${light ? 'brightness-0 invert' : ''}`}
    />
  );
}
