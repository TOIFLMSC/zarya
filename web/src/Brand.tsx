export function Mark() {
  return (
    <svg className="mark" viewBox="0 0 40 40" fill="none" aria-hidden="true">
      <circle cx="20" cy="20" r="16" stroke="currentColor" strokeWidth="1" />
      <path
        d="M20 3L23.5 16.5L37 20L23.5 23.5L20 37L16.5 23.5L3 20L16.5 16.5Z"
        fill="currentColor"
      />
    </svg>
  );
}
const portraitUrl = new URL("./assets/zarya-avatar-v1.png", import.meta.url)
  .href;
export function Portrait({ className = "" }: { className?: string }) {
  return (
    <img
      className={`portrait ${className}`}
      src={portraitUrl}
      alt=""
      width={256}
      height={256}
    />
  );
}
