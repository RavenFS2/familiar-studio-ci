import type { Meta, StoryObj } from "@storybook/react-vite";
import { ProjectTeamPanel } from "./ProjectTeamPanel";
import { projectTeamFixture } from "./ProjectTeamPanel.fixture";
import { StoryQueryRouter } from "@/storybook/StoryProviders";

const meta = {
  title: "Components/Shell/ProjectTeamPanel",
  component: ProjectTeamPanel,
  args: { state: projectTeamFixture, defaultExpanded: true },
  decorators: [
    (Story) => (
      <div className="mx-auto max-w-4xl bg-background py-6 text-foreground">
        <StoryQueryRouter>
          <Story />
        </StoryQueryRouter>
      </div>
    ),
  ],
} satisfies Meta<typeof ProjectTeamPanel>;
export default meta;
type Story = StoryObj<typeof meta>;
export const TeamWorking: Story = {};
export const RightRail: Story = {
  args: { docked: true },
  decorators: [
    (Story) => (
      <div className="flex h-[700px] w-[360px] max-w-full flex-col rounded-xl border border-border bg-card">
        <Story />
      </div>
    ),
  ],
};
export const Collapsed: Story = { args: { defaultExpanded: false } };
export const IndependentProposals: Story = {
  args: {
    state: { ...projectTeamFixture, phase: "blind", proposals: {}, discussion: [], decision: null },
  },
};
export const RefreshFailed: Story = {
  args: { error: new Error("offline"), onRetry: () => undefined },
};
