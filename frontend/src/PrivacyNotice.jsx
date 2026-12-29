// Shown under every free-text field whose contents may leave the app (expense descriptions, chat).
export const PRIVACY_NOTE = "Don't enter card numbers, account numbers, passwords or other sensitive details. Chat messages are sent to an AI provider (Anthropic).";

export default function PrivacyNotice({ className = 'mt-1' }) {
  return <p className={`${className} text-xs text-gray-500`}>{PRIVACY_NOTE}</p>;
}
