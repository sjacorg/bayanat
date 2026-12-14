import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vitepress";
import { withMermaid } from "vitepress-plugin-mermaid";

// Version comes from pyproject.toml so the nav badge cannot go stale.
const pyproject = readFileSync(
  fileURLToPath(new URL("../../pyproject.toml", import.meta.url)),
  "utf-8",
);
const version = pyproject.match(/^version\s*=\s*"([^"]+)"/m)?.[1];
if (!version) {
  throw new Error("Could not read version from pyproject.toml");
}

export default withMermaid(
  defineConfig({
    title: "Bayanat",
    description:
      "Open source platform for processing human rights violations and war crimes data",

    head: [["link", { rel: "icon", href: "/favicon.ico" }]],

    themeConfig: {
      logo: { src: "/logo.svg", alt: "Bayanat" },
      siteTitle: false,

      nav: [
        { text: "Guide", link: "/guide/what-is-bayanat" },
        { text: "Deployment", link: "/deployment/installation" },
        { text: "Methodology", link: "/methodology/analysis" },
        { text: "Security", link: "/security/threat-model" },
        {
          text: `v${version}`,
          link: "https://github.com/sjacorg/bayanat/releases",
        },
      ],

      sidebar: {
        "/guide/": [
          {
            text: "Introduction",
            items: [
              { text: "What is Bayanat?", link: "/guide/what-is-bayanat" },
            ],
          },
          {
            text: "Core Concepts",
            items: [
              { text: "Bulletins", link: "/guide/bulletins" },
              { text: "Actors", link: "/guide/actors" },
              { text: "Incidents", link: "/guide/incidents" },
              { text: "Events", link: "/guide/events" },
              { text: "Sources", link: "/guide/sources" },
              { text: "Locations", link: "/guide/locations" },
              { text: "Labels", link: "/guide/labels" },
            ],
          },
          {
            text: "Features",
            items: [
              { text: "Workflow", link: "/guide/workflow" },
              { text: "Search", link: "/guide/search" },
              { text: "Permissions", link: "/guide/permissions" },
              { text: "Access Control", link: "/guide/access-control" },
              { text: "Account Security", link: "/guide/account-security" },
              { text: "Revision History", link: "/guide/revision-history" },
              { text: "Activity Monitor", link: "/guide/activity" },
              { text: "Data Export", link: "/guide/data-export" },
              { text: "Video Deduplication", link: "/guide/deduplication" },
              { text: "OCR & Text Extraction", link: "/guide/ocr" },
              { text: "Transcription", link: "/guide/transcription" },
              { text: "Data Import", link: "/guide/data-import" },
              { text: "Media Import", link: "/guide/media-import" },
              { text: "Web Import", link: "/guide/web-import" },
              { text: "Bulk Operations", link: "/guide/bulk-operations" },
              { text: "Media Management", link: "/guide/media" },
              { text: "Redaction", link: "/guide/redaction" },
              { text: "Notifications", link: "/guide/notifications" },
              { text: "Map Visualization", link: "/guide/map-visualization" },
              { text: "Dynamic Fields", link: "/guide/dynamic-fields" },
            ],
          },
        ],
        "/deployment/": [
          {
            text: "Deployment",
            items: [
              { text: "Installation", link: "/deployment/installation" },
              { text: "Setup Wizard", link: "/deployment/setup-wizard" },
              { text: "Configuration", link: "/deployment/configuration" },
              { text: "Upgrading", link: "/deployment/upgrading" },
              { text: "Database Migrations", link: "/deployment/migrations" },
              { text: "Docker", link: "/deployment/docker" },
              { text: "Backups", link: "/deployment/backups" },
              { text: "AI Search", link: "/deployment/ai-search" },
              { text: "Auto-Update Runbook", link: "/deployment/auto-update-runbook" },
              { text: "Release Signing", link: "/deployment/release-signing" },
            ],
          },
        ],
        "/methodology/": [
          {
            text: "Methodology",
            items: [
              { text: "Analysis", link: "/methodology/analysis" },
              { text: "Missing Persons", link: "/methodology/missing-persons" },
              { text: "Verified Labels", link: "/methodology/verified-labels" },
              {
                text: "Unverified Labels",
                link: "/methodology/unverified-labels",
              },
            ],
          },
        ],
        "/security/": [
          {
            text: "Security",
            items: [
              { text: "Threat Model", link: "/security/threat-model" },
            ],
          },
        ],
      },

      socialLinks: [
        { icon: "github", link: "https://github.com/sjacorg/bayanat" },
      ],

      outline: {
        level: [2, 4],
      },

      search: {
        provider: "local",
      },

      editLink: {
        pattern: "https://github.com/sjacorg/bayanat/edit/main/docs/:path",
        text: "Edit this page on GitHub",
      },

      footer: {
        message:
          'Released under the AGPL-3.0 License. Developed by the <a href="https://syriaaccountability.org/">Syria Justice and Accountability Centre</a>.',
      },
    },
  }),
  {
    mermaid: {
      theme: "neutral",
    },
  }
);
