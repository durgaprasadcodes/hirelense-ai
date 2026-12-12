import { useRef, useState, useMemo, useCallback } from "react";
import api from "../api/api";
import { useAuth } from "../auth/AuthContext";
import Navbar from "../components/Navbar";
import uploadResumeImage from "../assets/upload_resume.png";
import AtsScoreCircle from "../components/AtsScoreCircle";
import LoadingAnimation4 from "../anim/LoadingAnimation4";
import { showSuccess, showError } from "../lib/toast";
import { saveAnalysis, loadAnalysis, clearAnalysis } from "../lib/analysisStorage";
import "../styles/Analysis.css";

import {
    Chart as ChartJS,
    ArcElement,
    Tooltip,
    Legend,
    CategoryScale,
    LinearScale,
    PointElement,
    LineElement,
    Filler,
    Title,
} from "chart.js";
import { Doughnut, Line } from "react-chartjs-2";

ChartJS.register(
    ArcElement, Tooltip, Legend, CategoryScale, LinearScale,
    PointElement, LineElement, Filler, Title
);

// ============================================================================
// CONSTANTS & HELPERS
// ============================================================================

const ATS_CATEGORIES = [
    { key: "technical_skills", label: "Technical skills" },
    { key: "experience", label: "Experience" },
    { key: "projects", label: "Projects" },
    { key: "education", label: "Education" },
    { key: "keywords", label: "Keywords" },
];

// Score tiers, checked from highest to lowest
const TIERS = [
    {
        min: 80,
        label: "Excellent Match",
        tone: "tone-excellent",
        description:
            "Exceptional alignment with target technical roles. Core competencies, project depth and professional standards are clearly validated.",
    },
    {
        min: 65,
        label: "Strong Match",
        tone: "tone-strong",
        description:
            "Solid foundational alignment with key requirements. Closing keyword gaps and quantifying project outcomes will move you into top candidate pools.",
    },
    {
        min: 50,
        label: "Moderate Match",
        tone: "tone-moderate",
        description:
            "Relevant qualifications detected, but gaps remain in tech stack coverage, quantified outcomes and structured experience.",
    },
    {
        min: 0,
        label: "Needs Improvement",
        tone: "tone-risk",
        description:
            "Significant gaps against standard ATS parsing benchmarks. Structural reorganization, skill alignment and project depth need attention.",
    },
];

const getTier = (score) => TIERS.find((t) => score >= t.min);

const clamp = (n, min, max) => Math.min(Math.max(n, min), max);
const asArray = (value) => (Array.isArray(value) ? value : []);

// Accepts a number or text like "85/100" and returns 0–100, or null if invalid
function parseAtsScore(value) {
    const raw =
        typeof value === "number"
            ? value
            : Number.parseInt(String(value ?? "").match(/\d{1,3}/)?.[0], 10);
    return Number.isFinite(raw) && raw >= 0 && raw <= 100 ? raw : null;
}

const getProjectScore = (p) => p?.final_score ?? p?.projects?.score ?? 0;

// Vertical gradient for the line-chart fill
function makeGradient(ctx, chartArea) {
    if (!chartArea) return "rgba(34, 211, 238, 0.45)";
    const g = ctx.createLinearGradient(0, chartArea.top, 0, chartArea.bottom);
    g.addColorStop(0, "rgba(34, 211, 238, 0.45)");
    g.addColorStop(1, "rgba(34, 211, 238, 0.00)");
