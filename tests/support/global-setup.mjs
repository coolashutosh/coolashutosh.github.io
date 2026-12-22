import { fixtureDir } from './fixture.mjs';

// Builds the fixture (backups and their thumbnails) once, before any browser starts.
export default function globalSetup() {
  fixtureDir({ thumbnails: true });
}
