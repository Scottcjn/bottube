// SPDX-License-Identifier: MIT
import { defineConfig } from 'tsup';

export default defineConfig({
  entry: ['src/index.ts'],
  format: ['cjs', 'esm'],
  outDir: 'dist',
  clean: true,
  tsconfig: 'tsconfig.json',
});
