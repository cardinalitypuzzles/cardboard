import { StateCreator } from "zustand";
import { immer } from "zustand/middleware/immer"; // eslint-disable-line

import { PuzzleTag } from "./types";
import { RootState } from "./store";
import {
  PuzzleSortColumn,
  PuzzleSortConfig,
  loadPuzzleSortConfig,
  nextPuzzleSortConfig,
  savePuzzleSortConfig,
} from "./utils";

export enum SOLVE_STATE_FILTER_OPTIONS {
  ALL = 1,
  UNSOLVED = 2, // Excludes all solved puzzles and their feeders.
  UNSOLVED_WITH_SOLVED_METAS = 3, // Includes unsolved feeders with solved metas.
}

export interface FilterSlice {
  filterSlice: {
    filterValue: string;
    solveStateFilter: SOLVE_STATE_FILTER_OPTIONS;
    tags: PuzzleTag[];
    sortConfig: PuzzleSortConfig | null;

    setFilterValue: (filterValue: string) => void;
    setSolveStateFilter: (solveStateFilter: SOLVE_STATE_FILTER_OPTIONS) => void;
    toggleFilterTag: (newTag: PuzzleTag) => void;
    toggleSortColumn: (column: PuzzleSortColumn) => void;
  };
}

export const filterSlice: StateCreator<
  RootState,
  [["zustand/devtools", never], ["zustand/immer", never]],
  [],
  FilterSlice
> = (set, get) => ({
  filterSlice: {
    filterValue: "",
    solveStateFilter: SOLVE_STATE_FILTER_OPTIONS.ALL,
    tags: [] as PuzzleTag[],
    sortConfig: loadPuzzleSortConfig(),

    setFilterValue: (filterValue: string) => {
      set((state) => {
        state.filterSlice.filterValue = filterValue;
      });
    },
    setSolveStateFilter: (solveStateFilter: SOLVE_STATE_FILTER_OPTIONS) => {
      set((state) => {
        state.filterSlice.solveStateFilter = solveStateFilter;
      });
    },
    toggleFilterTag: (newTag: PuzzleTag) => {
      set((state) => {
        if (
          state.filterSlice.tags
            .map((tag: PuzzleTag) => tag.name)
            .includes(newTag.name)
        ) {
          state.filterSlice.tags = state.filterSlice.tags.filter(
            (tag: PuzzleTag) => tag.name !== newTag.name
          );
          return;
        }

        state.filterSlice.tags = state.filterSlice.tags.concat([newTag]);
      });
    },
    toggleSortColumn: (column: PuzzleSortColumn) => {
      const next = nextPuzzleSortConfig(get().filterSlice.sortConfig, column);
      savePuzzleSortConfig(next);
      set((state) => {
        state.filterSlice.sortConfig = next;
      });
    },
  },
});

export default filterSlice;
