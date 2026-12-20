// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"errors"
	"slices"
)

// ServiceTier uses the Responses wire IDs. The zero value keeps pre-existing
// tasks on the original request shape with service_tier omitted.
type ServiceTier string

const (
	Standard  ServiceTier = ""
	Fast      ServiceTier = "priority"
	Ultrafast ServiceTier = "ultrafast"
)

func ParseServiceTier(value string) (ServiceTier, error) {
	switch value {
	case "standard", "default":
		return Standard, nil
	case "fast", "priority":
		return Fast, nil
	case "ultrafast":
		return Ultrafast, nil
	default:
		return Standard, errors.New("choose standard, fast or ultrafast for service_tier")
	}
}

func (t ServiceTier) Name() string {
	switch t {
	case Standard:
		return "standard"
	case Fast:
		return "fast"
	default:
		return string(t)
	}
}

// Accepts allows the wire ID or speed alias for an explicit tier.
// Standard requests leave the choice to the provider.
func (t ServiceTier) Accepts(id string) bool {
	return t == Standard || id == string(t) || id == t.Name()
}

// Prefer the account's explicit service_tiers list, even when empty. Older
// catalogs describe the same options by their user-facing speed names.
func (m Model) Supports(tier ServiceTier) bool {
	if tier == Standard {
		return true
	}
	if tier != Fast && tier != Ultrafast {
		return false
	}
	if m.ServiceTiers == nil {
		return slices.Contains(m.AdditionalSpeedTiers, tier.Name())
	}
	return slices.ContainsFunc(m.ServiceTiers, func(entry CatalogTier) bool {
		return tier.Accepts(entry.ID)
	})
}
