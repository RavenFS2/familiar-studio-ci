import type { Meta, StoryObj } from "@storybook/react-vite";
import { StoryQueryRouter } from "@/storybook/StoryProviders";
import { JarvisPanel } from "./JarvisPanel";
import { jarvisFixture } from "./JarvisPanel.fixture";

const meta = {
  title: "Components/Shell/JarvisPanel",
  component: JarvisPanel,
  args: { profile: jarvisFixture, onRetry: () => undefined },
  decorators: [
    (Story) => (
      <StoryQueryRouter>
        <div className="flex h-[760px] w-[360px] max-w-full flex-col rounded-xl border border-border bg-card text-foreground">
          <Story />
        </div>
      </StoryQueryRouter>
    ),
  ],
} satisfies Meta<typeof JarvisPanel>;
export default meta;
type Story = StoryObj<typeof meta>;
export const Portfolio: Story = {};
export const Paused: Story = { args: { profile: { ...jarvisFixture, paused: true } } };
