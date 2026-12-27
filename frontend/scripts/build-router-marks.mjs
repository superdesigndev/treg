// Run `node scripts/build-router-marks.mjs` in frontend after updating the benchmark or logos.
// Bake the hero's silver treatment once. Native-size SVGs still power the detailed table.
import { execFileSync } from "node:child_process";
import { chromium } from "playwright";
import { readFile, writeFile } from "node:fs/promises";

const web = new URL("../../src/treg/web/", import.meta.url);
const dir = new URL("media/treg-router/", web);
const snapshot = JSON.parse(await readFile(new URL("benchmarks.json", dir), "utf8"));
const vendors = Object.keys(snapshot.names);
const size = 80;
const browser = await chromium.launch(process.env.CHROME_CHANNEL ? { channel: process.env.CHROME_CHANNEL } : {});
try {
  const featured = [
    "firecrawl",
    "exa",
    "hunter",
    "blitzapi",
    "icypeas",
    "findymail",
    "lusha",
    "leadocean",
    "wiza",
    "contactout",
    "leadsforge",
    "fiber-ai",
    "airscale",
  ];
  const catalog = [
    "apify",
    "diffbot",
    "tavily",
    "zerobounce",
    "trestleiq",
    "semrush",
    "lever",
    "datagma",
    "perplexity",
    "openrouter",
    "brightdata",
    "bravesearch",
    "serpapi",
    "linkup",
    "dataforseo",
    "coresignal",
    "bounceban",
    "theirstack",
    "ashby",
    "cloro",
    "crawl4ai",
    "firmable",
    "fundable",
    "greenhouse",
    "jobspipe",
    "octen",
    "serper",
    "spidercloud",
    "tinyfish",
    "valyu",
    "adyntel",
  ];
  const names = [...new Set([...featured, ...vendors, ...catalog])];
  const invert = new Set([
    "tavily",
    "trestleiq",
    "linkup",
    "zerobounce",
    "bravesearch",
    "coresignal",
    "adyntel",
    "firecrawl",
    "filtrat-finder",
    "limadata",
    "exa",
    "hunter",
    "airscale",
    "leadocean",
    "lusha",
    "leadsforge",
    "contactout",
    "anymailfinder",
    "tomba",
    "surfe",
    "aviato",
    "parallel",
  ]);
  // Contrast, final brightness and optional exposure before thresholding.
  // Remove the baked-in background on vendor favicons in this hero only.
  const levels = {
    fundable: [4, 1, 0.82],
    ashby: [4, 1, 0.82],
    greenhouse: [4, 1, 0.8],
    branddev: [5, 1, 0.75],
    adyntel: [4, 1, 0.92],
    firmable: [1, 2.3],
    spidercloud: [1, 2],
    companyenrich: [4, 1, 0.8],
    aiark: [5, 1, 0.78],
    forager: [4, 1, 0.78],
    enrow: [4, 1, 0.82],
    lever: [5, 1, 0.78],
    prospeo: [5, 1, 0.8],
    dropcontact: [5, 1, 0.7],
    datagma: [5, 1, 0.8],
    pdl: [5, 1, 0.72],
    brightdata: [7, 1, 0.65],
    serpapi: [7, 1, 0.65],
    firecrawl: [1, 2.5],
    hunter: [1, 2.6],
    blitzapi: [3.5, 1],
    tavily: [1, 2.6],
    exa: [1, 2],
    leadsforge: [1, 2.2],
    trestleiq: [1, 2],
    semrush: [1, 2],
    crustdata: [1, 4.2],
    limadata: [1, 4.6],
    upcell: [1, 2.6],
    getleadsio: [5, 1, 0.65],
    orbisearch: [5, 1, 0.72],
  };
  const cols = 10;
  const page = await browser.newPage({
    viewport: { width: size * cols, height: size * Math.ceil(names.length / cols) },
  });
  const icons = await Promise.all(names.map(async (name) => {
    if (!/^[a-z0-9_-]+$/.test(name)) throw new Error("Invalid logo name " + name);
    const svg = await readFile(new URL("logos/" + name + ".svg", web));
    const [contrast, boost, pre = 1] = levels[name] || [1.6, 1.5];
    const filter = `grayscale(1) invert(${+invert.has(name)}) brightness(${pre}) contrast(${contrast}) brightness(${boost}) url(#silver)`;
    return `<img style="filter:${filter}" src="data:image/svg+xml;base64,${svg.toString("base64")}">`;
  }));
  await page.setContent(`
    <style>
      body { margin:0; display:grid; grid-template-columns:repeat(${cols},${size}px) }
      img { width:${size}px; height:${size}px; object-fit:contain }
    </style>
    <svg width="0" height="0" style="position:absolute"><defs>
      <filter id="silver" color-interpolation-filters="sRGB">
        <feColorMatrix values="0 0 0 0 .93  0 0 0 0 .96  0 0 0 0 1  1 0 0 0 0"/>
        <feComposite in2="SourceGraphic" operator="in"/>
      </filter>
    </defs></svg>${icons.join("")}`);
  await page.evaluate(() => Promise.all([...document.images].map((img) => img.decode())));
  const sheet = await page.screenshot({ omitBackground: true });
  const marks = await page.evaluate(async ({ names, png, cols, size }) => {
    const atlas = new Image();
    atlas.src = png;
    await atlas.decode();
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = size;
    const ctx = canvas.getContext("2d");
    return Object.fromEntries(names.map((name, i) => {
      ctx.clearRect(0, 0, size, size);
      ctx.drawImage(atlas, -(i % cols) * size, -Math.floor(i / cols) * size);
      // Keep only the monochrome silhouette. Quantise alpha at twice the display size.
      const pixels = ctx.getImageData(0, 0, size, size);
      for (let j = 0; j < pixels.data.length; j += 4) {
        pixels.data[j] = 237;
        pixels.data[j + 1] = 245;
        pixels.data[j + 2] = 255;
        pixels.data[j + 3] = Math.round(pixels.data[j + 3] / 8) * 8;
      }
      ctx.putImageData(pixels, 0, 0);
      return [name, canvas.toDataURL()];
    }));
  }, { names, cols, size, png: "data:image/png;base64," + sheet.toString("base64") });
  // cwebp omits the repeated browser colour profile and losslessly packs the masks.
  for (const [name, url] of Object.entries(marks)) {
    const input = Buffer.from(url.split(",")[1], "base64");
    const bytes = execFileSync("cwebp", ["-quiet", "-z", "9", "-o", "-", "--", "-"], { input });
    marks[name] = "data:image/webp;base64," + bytes.toString("base64");
  }
  await writeFile(new URL("orbit-marks.json", dir), JSON.stringify(marks, null, 2) + "\n");
} finally {
  await browser.close();
}
