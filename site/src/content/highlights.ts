interface Highlight {
  slug: string;
  title: string;
  takeaway: string;
  source: string;
  category?: string;
}

export const highlightsByDate: Record<string, Highlight[]> = {
  "2026-12-11": [
    {
      slug: "proteins-language-models-c2f7", title: "Can Geneformer label cells but miss their order?", category: "single-cell",
      source: "biorxiv:10.64898/2026.12.07.772107",
      takeaway: "In one corneal dataset, fine-tuning improved stage labels while the correlation with maturation order fell to nearly zero.",
    },
    {
      slug: "biological-brain-types-006a", title: "Where does gene expression change at a tissue boundary?",
      source: "biorxiv:10.64898/2026.12.08.772224",
      takeaway: "HERO-ST reduced prediction errors at tissue boundaries even when a competing model scored better across the whole image.",
    },
    {
      slug: "visualization-gfaidx-7f7d", title: "Which way does a sunflower DNA fragment face?",
      source: "biorxiv:10.64898/2026.12.07.771757",
      takeaway: "Strand-seq helped researchers spot reversed segments and close gaps in the sunflower reference genome.",
    },
  ],
};
