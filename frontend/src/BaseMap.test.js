import { loadBasemapChoice, saveBasemapChoice } from "./components/BaseMap";
import { BASEMAP_STYLES } from "./config";

jest.mock("react-leaflet", () => ({ TileLayer: () => null, useMap: () => ({}) }));

describe("basemap choice", () => {
  beforeEach(() => window.localStorage.clear());

  it("defaults to the Modern style", () => {
    expect(loadBasemapChoice()).toBe("liberty");
    expect(BASEMAP_STYLES[0].label).toBe("Modern");
  });

  it("remembers a valid choice and ignores unknown ones", () => {
    saveBasemapChoice("dark");
    expect(loadBasemapChoice()).toBe("dark");
    window.localStorage.setItem("bp.basemap", "nonsense");
    expect(loadBasemapChoice()).toBe("liberty");
  });

  it("uses only keyless OpenFreeMap styles with attribution", () => {
    BASEMAP_STYLES.forEach((s) => {
      expect(s.url).toMatch(/^https:\/\/tiles\.openfreemap\.org\/styles\//);
      expect(s.attribution).toMatch(/OpenStreetMap/);
    });
  });
});
