import { expect, test } from "@playwright/test";

test("Aasai Ammavasai artwork leaves the live and captured selfie visible", async ({ page }) => {
  await page.goto("/frames/aasai-ammavasai.webp");
  const samples = await page.evaluate(async () => {
    const { renderPoster, WIDTH, HEIGHT } = await import("/src/lib/renderer.ts");
    const { frameAsset, framesSettled } = await import("/src/lib/frameAssets.ts");
    const { templates } = await import("/src/templates/index.ts");
    const canvas = document.createElement("canvas");
    canvas.width = WIDTH;
    canvas.height = HEIGHT;
    const context = canvas.getContext("2d")!;
    const camera = document.createElement("canvas");
    camera.width = 640;
    camera.height = 480;
    const cameraContext = camera.getContext("2d")!;
    cameraContext.fillStyle = "rgb(15, 210, 90)";
    cameraContext.fillRect(0, 0, camera.width, camera.height);

    const results = [];
    for (const id of [templates[0].id, "ammavasai", "aasai-ammavasai"]) {
      const template = { ...templates[0], id };
      await framesSettled([template]);
      if (frameAsset(template).status !== "ready") throw new Error("Artwork failed to load");
      const state = { template, selfie: null, products: [], logo: null, layout: "gallery" as const };
      const readPixel = (y: number) => Array.from(context.getImageData(WIDTH / 2, y, 1, 1).data);
      renderPoster(context, state);
      const header = readPixel(250);
      renderPoster(context, { ...state, video: camera });
      const live = readPixel(820);
      const liveHeader = readPixel(250);
      const photo = new Image();
      photo.src = camera.toDataURL();
      await photo.decode();
      renderPoster(context, {
        ...state,
        selfie: { id: "selfie", image: photo, adjust: { x: 0, y: 0, zoom: 1 } },
      });
      results.push({ live, captured: readPixel(820), header, liveHeader });
    }
    return results;
  });

  for (const { live, captured, header, liveHeader } of samples) {
    expect(live).toEqual([15, 210, 90, 255]);
    expect(captured).toEqual(live);
    expect(liveHeader).toEqual(header);
  }
});
