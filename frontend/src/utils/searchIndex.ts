import type { Person } from "../types/api";

export interface IndexedPerson {
  person: Person;
  primaryEmail: string;
  nameNorm: string;
  salutationNorm: string;
  emailNorm: string;
  orgRoleNorm: string;
  fullBlob: string;
}

export function getPrimaryEmail(person: Person): string {
  const emails = person.channels.filter(
    (c) => c.channel_type === "email" || c.channel_type === "work_email",
  );
  const primary = emails.find((c) => c.is_primary) || emails[0];
  return primary ? primary.value : "";
}

export function buildPeopleSearchIndex(people: Person[]): IndexedPerson[] {
  const index = new Array<IndexedPerson>(people.length);
  for (let i = 0; i < people.length; i += 1) {
    const p = people[i];
    const primaryEmail = getPrimaryEmail(p);
    const nameNorm = p.name.toLowerCase();
    const salutationNorm = p.salutation_name.toLowerCase();
    const channelValues = p.channels.map((c) => c.value).join(" ").toLowerCase();
    const emailNorm = primaryEmail.toLowerCase();
    const orgRoleNorm = `${p.affiliation} ${p.position} ${p.circle} ${p.geography}`.toLowerCase();
    const fullBlob = `${nameNorm}\t${salutationNorm}\t${orgRoleNorm}\t${channelValues}\t${p.history.toLowerCase()}\t${p.private_notes.toLowerCase()}\t${p.followup_plan.toLowerCase()}`;
    index[i] = {
      person: p,
      primaryEmail,
      nameNorm,
      salutationNorm,
      emailNorm,
      orgRoleNorm,
      fullBlob,
    };
  }
  return index;
}

export function filterAndRankPeople(
  index: IndexedPerson[],
  rawQuery: string,
  circleFilter: string,
): IndexedPerson[] {
  const trimmed = rawQuery.trim().toLowerCase();
  const hasCircle = circleFilter.length > 0;

  if (!trimmed && !hasCircle) {
    return index;
  }

  if (!trimmed && hasCircle) {
    return index.filter((entry) => entry.person.circle === circleFilter);
  }

  const tokens = trimmed.split(/\s+/);
  const tokenCount = tokens.length;
  const firstToken = tokens[0];
  const scored: Array<{ entry: IndexedPerson; score: number }> = [];

  for (let i = 0; i < index.length; i += 1) {
    const entry = index[i];
    if (hasCircle && entry.person.circle !== circleFilter) {
      continue;
    }

    let matchedAll = true;
    for (let t = 0; t < tokenCount; t += 1) {
      if (!entry.fullBlob.includes(tokens[t])) {
        matchedAll = false;
        break;
      }
    }
    if (!matchedAll) {
      continue;
    }

    let score = 5;
    if (entry.nameNorm.startsWith(firstToken)) {
      score += 100;
    } else if (entry.nameNorm.includes(trimmed)) {
      score += 70;
    } else if (entry.nameNorm.includes(firstToken)) {
      score += 50;
    }

    if (entry.emailNorm.includes(firstToken) || entry.salutationNorm.includes(firstToken)) {
      score += 35;
    }
    if (entry.orgRoleNorm.includes(firstToken)) {
      score += 20;
    }

    scored.push({ entry, score });
  }

  scored.sort((a, b) => {
    if (b.score !== a.score) {
      return b.score - a.score;
    }
    if (a.entry.person.sort_order !== b.entry.person.sort_order) {
      return a.entry.person.sort_order - b.entry.person.sort_order;
    }
    return a.entry.nameNorm.localeCompare(b.entry.nameNorm);
  });

  return scored.map((s) => s.entry);
}
