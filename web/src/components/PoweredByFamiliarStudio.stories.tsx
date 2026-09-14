import type { Meta, StoryObj } from "@storybook/react-vite";
import { PoweredByFamiliarStudio } from "./PoweredByFamiliarStudio";

const meta = {
  title: "Components/PoweredByFamiliarStudio",
  component: PoweredByFamiliarStudio,
  tags: ["visual-snapshot"],
} satisfies Meta<typeof PoweredByFamiliarStudio>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};
