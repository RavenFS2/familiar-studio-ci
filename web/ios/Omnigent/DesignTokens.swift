import SwiftUI

enum DesignTokens {
  static let radius: CGFloat = 8

  static let lightBackground = Color(red: 0.984, green: 0.980, blue: 1.000) // #FBFAFF
  static let lightForeground = Color(red: 0.067, green: 0.067, blue: 0.067) // #111111
  static let lightMutedForeground = Color(red: 0.435, green: 0.435, blue: 0.435)
  static let lightBorder = Color(red: 0.894, green: 0.875, blue: 0.933) // #E4DFEE

  static let darkBackground = Color(red: 0.039, green: 0.031, blue: 0.071) // #0A0812
  static let darkForeground = Color(red: 0.957, green: 0.961, blue: 0.969)
  static let darkMutedForeground = Color(red: 0.572, green: 0.643, blue: 0.702)
  static let darkBorder = Color(red: 0.165, green: 0.125, blue: 0.251) // #2A2040

  static func background(_ scheme: ColorScheme) -> Color {
    scheme == .dark ? darkBackground : lightBackground
  }

  static func foreground(_ scheme: ColorScheme) -> Color {
    scheme == .dark ? darkForeground : lightForeground
  }

  static func mutedForeground(_ scheme: ColorScheme) -> Color {
    scheme == .dark ? darkMutedForeground : lightMutedForeground
  }

  static func border(_ scheme: ColorScheme) -> Color {
    scheme == .dark ? darkBorder : lightBorder
  }
}
