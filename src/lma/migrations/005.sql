CREATE UNIQUE INDEX candidates_case_id ON candidates(case_id, id);
CREATE UNIQUE INDEX evidence_case_id ON evidence(case_id, id);

CREATE TABLE candidate_evidence (
    case_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    polarity TEXT NOT NULL CHECK (polarity IN ('supports', 'contradicts', 'context')),
    rationale TEXT NOT NULL,
    same_origin_as TEXT,
    PRIMARY KEY(candidate_id, evidence_id),
    FOREIGN KEY(case_id, candidate_id) REFERENCES candidates(case_id, id),
    FOREIGN KEY(case_id, evidence_id) REFERENCES evidence(case_id, id),
    FOREIGN KEY(case_id, same_origin_as) REFERENCES evidence(case_id, id)
);
