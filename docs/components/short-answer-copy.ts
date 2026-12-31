export interface ShortAnswerRow {
  tool: string;
  job: string;
}
export interface ShortAnswerFaq {
  question: string;
  answer: string;
}
export interface ShortAnswerSource {
  label: string;
  href: string;
}
export interface ShortAnswerCopy {
  title: string;
  description: string;
  heading: string;
  lead: string;
  shortHeading: string;
  shortAnswer: string;
  tableHeading: string;
  colTool: string;
  colJob: string;
  rows: ShortAnswerRow[];
  faqHeading: string;
  faqs: ShortAnswerFaq[];
  sourcesHeading: string;
  sources: ShortAnswerSource[];
  guideLabel: string;
  guidePath: string;
  englishLabel: string;
}
