// The people behind Bengaluru Pulse, shown on the About page.
//
// Only add verified details supplied by the team themselves. Leave the list empty rather
// than publishing placeholder people. Each entry:
//   { name: "Full name", photo: "team/first-name.jpg", department: "Dept. of ...", role: "e.g. Backend & routing",
//     contribution: "One sentence on what they built.",
//     links: [{ label: "GitHub", href: "https://github.com/..." }] }
// photo, department, role, contribution and links are optional. A photo path is relative to
// frontend/public (put the file in public/team/). Without a photo the card shows initials.
const DEPT = "Department of Artificial Intelligence and Machine Learning";
const ROLE = "Core contributor";
const ABOUT = "Developer and contributor to Bengaluru Pulse.";

export const TEAM = [
  { name: "Isaiah Melvin Issac", department: DEPT, role: ROLE, contribution: ABOUT },
  { name: "Mourya Reddy V", department: DEPT, role: ROLE, contribution: ABOUT },
  { name: "S Akshita Sai", department: DEPT, role: ROLE, contribution: ABOUT },
  { name: "Thejashwini R", department: DEPT, role: ROLE, contribution: ABOUT },
];

// Optional project context, e.g. { institution: "...", programme: "...", guide: "..." }.
// Leave fields empty (null) until confirmed.
export const PROJECT_CONTEXT = { institution: null, programme: null, guide: null };
