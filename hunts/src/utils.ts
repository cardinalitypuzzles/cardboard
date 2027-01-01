import { SPECIAL_TAG_ORDER } from "./constants";
import { Puzzle, PuzzleTag } from "./types";

export function isLightColor(color: string): boolean {
  const hex = color.replace(/^#/, "");
  if (hex.length !== 6) {
    return false;
  }
  const r = parseInt(hex.slice(0, 2), 16);
  const g = parseInt(hex.slice(2, 4), 16);
  const b = parseInt(hex.slice(4, 6), 16);
  if (Number.isNaN(r) || Number.isNaN(g) || Number.isNaN(b)) {
    return false;
  }
  const brightness = (r * 299 + g * 587 + b * 114) / 1000;
  return brightness >= 140;
}

export function sortPuzzleTags(tags: PuzzleTag[]): PuzzleTag[] {
  const priorityMap = new Map(
    SPECIAL_TAG_ORDER.map((name, idx) => [name.toLowerCase(), idx])
  );
  return [...tags].sort((a, b) => {
    const aRank = priorityMap.get(a.name.toLowerCase());
    const bRank = priorityMap.get(b.name.toLowerCase());
    if (aRank !== undefined && bRank !== undefined) {
      return aRank - bRank;
    }
    if (aRank !== undefined) {
      return -1;
    }
    if (bRank !== undefined) {
      return 1;
    }
    return a.id - b.id;
  });
}

export type PuzzleSortColumn = "name" | "created" | "status" | "answer";
export type PuzzleSortDirection = "asc" | "desc";

export interface PuzzleSortConfig {
  column: PuzzleSortColumn;
  direction: PuzzleSortDirection;
}

const PUZZLE_SORT_STORAGE_KEY = "cardboard-puzzle-sort";

const VALID_SORT_COLUMNS = new Set<string>([
  "name",
  "created",
  "status",
  "answer",
]);

const UNSOLVED_STATUS_ORDER: Record<string, number> = {
  EXTRACTION: 0,
  SOLVING: 1,
  STUCK: 2,
  PENDING: 3,
};

export function loadPuzzleSortConfig(): PuzzleSortConfig | null {
  try {
    const raw = localStorage.getItem(PUZZLE_SORT_STORAGE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw);
    if (
      parsed &&
      typeof parsed === "object" &&
      typeof parsed.column === "string" &&
      VALID_SORT_COLUMNS.has(parsed.column) &&
      (parsed.direction === "asc" || parsed.direction === "desc")
    ) {
      return {
        column: parsed.column as PuzzleSortColumn,
        direction: parsed.direction,
      };
    }
  } catch {
    // Ignore storage or JSON errors and fall back to default sort.
  }
  return null;
}

export function savePuzzleSortConfig(config: PuzzleSortConfig | null): void {
  try {
    if (config) {
      localStorage.setItem(PUZZLE_SORT_STORAGE_KEY, JSON.stringify(config));
    } else {
      localStorage.removeItem(PUZZLE_SORT_STORAGE_KEY);
    }
  } catch {
    // Ignore storage errors (e.g. private browsing quota).
  }
}

export function nextPuzzleSortConfig(
  current: PuzzleSortConfig | null,
  column: PuzzleSortColumn
): PuzzleSortConfig | null {
  const firstDir: PuzzleSortDirection = column === "created" ? "desc" : "asc";
  const secondDir: PuzzleSortDirection = firstDir === "asc" ? "desc" : "asc";
  if (!current || current.column !== column) {
    return { column, direction: firstDir };
  }
  if (current.direction === firstDir) {
    return { column, direction: secondDir };
  }
  return null;
}

function getPuzzlePriority(puzzle: Puzzle): number {
  if (puzzle.tags.some((x) => x.is_high_pri)) {
    return 1;
  }
  if (puzzle.tags.some((x) => x.is_low_pri)) {
    return -1;
  }
  return 0;
}

function getPuzzleAnswerText(puzzle: Puzzle): string {
  return (puzzle.guesses || [])
    .map((guess) => guess.text)
    .join(", ")
    .trim();
}

export function makePuzzleComparator(sortConfig: PuzzleSortConfig | null) {
  return (a: Puzzle, b: Puzzle): number => {
    // Solved puzzles should appear below unsolved ones
    if (a.status === "SOLVED" && b.status !== "SOLVED") {
      return 1;
    }
    if (b.status === "SOLVED" && a.status !== "SOLVED") {
      return -1;
    }
    // Feeders before metas
    if (!a.is_meta && b.is_meta) {
      return -1;
    }
    if (a.is_meta && !b.is_meta) {
      return 1;
    }

    if (sortConfig) {
      const dir = sortConfig.direction === "asc" ? 1 : -1;
      let cmp = 0;

      if (sortConfig.column === "name") {
        cmp =
          a.name.localeCompare(b.name, undefined, {
            sensitivity: "base",
            numeric: true,
          }) * dir;
      } else if (sortConfig.column === "created") {
        cmp = (Date.parse(a.created_on) - Date.parse(b.created_on)) * dir;
      } else if (sortConfig.column === "status") {
        cmp =
          ((UNSOLVED_STATUS_ORDER[a.status] ?? 99) -
            (UNSOLVED_STATUS_ORDER[b.status] ?? 99)) *
          dir;
      } else if (sortConfig.column === "answer") {
        const aAns = getPuzzleAnswerText(a);
        const bAns = getPuzzleAnswerText(b);
        if (aAns && !bAns) {
          return -1;
        }
        if (!aAns && bAns) {
          return 1;
        }
        if (aAns && bAns) {
          cmp =
            aAns.localeCompare(bAns, undefined, {
              sensitivity: "base",
              numeric: true,
            }) * dir;
        }
      }

      if (cmp !== 0) {
        return cmp;
      }
    }

    // High-priority before untagged before low-priority
    const priDiff = getPuzzlePriority(b) - getPuzzlePriority(a);
    if (priDiff !== 0) {
      return priDiff;
    }
    // Newer puzzles before old ones
    const timeDiff = Date.parse(b.created_on) - Date.parse(a.created_on);
    if (timeDiff !== 0) {
      return timeDiff;
    }
    return a.id - b.id;
  };
}

export function puzzleComparator(a: Puzzle, b: Puzzle) {
  return makePuzzleComparator(null)(a, b);
}
