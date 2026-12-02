/**
 * In-app rating prompt (App Store search visibility, 2026-12-02).
 *
 * Ratings count and average feed Apple's search ranking, and a new
 * app starts with neither. The prompt fires at a genuinely positive
 * moment — the user just finished their Feed for the third day in a
 * row (recordFeedCompletion in lib/streaks calls maybePromptReview
 * with the new run length) — never on launch, never mid-story.
 *
 * Guard rails:
 * - Once per app version, ever (AsyncStorage flag). The flag is set
 *   before the request so a suppressed dialog still counts as the
 *   version's one attempt.
 * - iOS decides whether the dialog actually appears (Apple caps
 *   prompts at 3 per user per year); requestReview is a request,
 *   not a guarantee, and there is no callback either way.
 * - Native only: no prompt on web, and any failure is swallowed —
 *   a rating prompt must never break the reading flow.
 */
import AsyncStorage from "@react-native-async-storage/async-storage";
import Constants from "expo-constants";
import { Platform } from "react-native";

const PROMPT_KEY = "@crrnt/review-prompt/v1";
export const REVIEW_PROMPT_MIN_STREAK = 3;
const PROMPT_DELAY_MS = 2500;

export interface ReviewPromptRecord {
  lastPromptedVersion: string;
  lastPromptedAt: string;
}

/** Pure decision, kept separate so the rule is testable without native modules. */
export function shouldPromptReview(input: {
  streakRun: number;
  appVersion: string;
  record: ReviewPromptRecord | null;
}): boolean {
  if (input.streakRun < REVIEW_PROMPT_MIN_STREAK) return false;
  if (input.record && input.record.lastPromptedVersion === input.appVersion) return false;
  return true;
}

async function loadRecord(): Promise<ReviewPromptRecord | null> {
  try {
    const raw = await AsyncStorage.getItem(PROMPT_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as ReviewPromptRecord;
    return parsed && typeof parsed.lastPromptedVersion === "string" ? parsed : null;
  } catch {
    return null;
  }
}

/**
 * Ask iOS for the rating dialog if this completion earns it.
 * `streakRun` is the consecutive-day run ending today, computed by
 * the streak store at latch time.
 */
export async function maybePromptReview(streakRun: number): Promise<void> {
  try {
    if (Platform.OS === "web") return;
    const appVersion = Constants.expoConfig?.version ?? "unknown";
    const record = await loadRecord();
    if (!shouldPromptReview({ streakRun, appVersion, record })) return;
    const next: ReviewPromptRecord = {
      lastPromptedVersion: appVersion,
      lastPromptedAt: new Date().toISOString(),
    };
    await AsyncStorage.setItem(PROMPT_KEY, JSON.stringify(next));
    await new Promise((resolve) => setTimeout(resolve, PROMPT_DELAY_MS));
    const StoreReview = await import("expo-store-review");
    if (await StoreReview.hasAction()) {
      await StoreReview.requestReview();
    }
  } catch {
    // Non-critical: never let a rating prompt break reading.
  }
}
