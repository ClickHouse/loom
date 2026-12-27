# frozen_string_literal: true

module ClickHouse
  module Loom
    # The person has not approved the bot, or their consent ended (reason
    # delegation_required). Show consent_link to that person alone; "" when the server
    # signed none. The message never holds the link, and the client neither renews its
    # token nor resends the call for it.
    class DelegationRequired < AuthInvalid
      def consent_link
        detail["consent_link"].to_s
      end
    end

    # A write refused for the label the server would store it under (derivation_required,
    # derivation_unknown, derived_from_mirror, label_too_wide, per_item_label_over_limit):
    # nothing was stored. namespaces names the namespaces the write read, as the body lists
    # them; [] when it names none.
    class LabelRefused < ValidationFailed
      def namespaces
        listed = detail["namespaces"]
        listed.is_a?(Array) ? listed.map(&:to_s) : []
      end
    end
  end
end
