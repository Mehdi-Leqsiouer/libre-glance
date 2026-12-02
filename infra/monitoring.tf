variable "alert_email" {
  description = "Where the alerts are sent. Not in the repo: set TF_VAR_alert_email (CI: the ALERT_EMAIL variable)."
  type        = string
}

locals {
  # Cloud Run captures plain-text logs without a severity, so the Python level is matched in the text.
  error_log = "resource.type=\"cloud_run_revision\" AND (severity>=ERROR OR textPayload=~\"^(ERROR|CRITICAL)[: ]\")"
}

resource "google_monitoring_notification_channel" "email" {
  display_name = "LibreGlance alerts"
  type         = "email"
  labels       = { email_address = var.alert_email }
  depends_on   = [google_project_service.apis]
}

resource "google_logging_metric" "errors" {
  name   = "libreglance_errors"
  filter = local.error_log

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
  depends_on = [google_project_service.apis]
}

# One line per minute from /tick: its absence means the scheduler, Pub/Sub or the service is down.
resource "google_logging_metric" "ticks" {
  name   = "libreglance_ticks"
  filter = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"libreglance-poll\" AND textPayload:\"libreglance.poll: queued\""

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
  depends_on = [google_project_service.apis]
}

resource "google_monitoring_alert_policy" "server_errors" {
  display_name = "LibreGlance: HTTP 5xx"
  combiner     = "OR"

  conditions {
    display_name = "More than 2 server errors in 5 minutes"
    condition_threshold {
      filter          = "resource.type=\"cloud_run_revision\" AND metric.type=\"run.googleapis.com/request_count\" AND metric.labels.response_code_class=\"5xx\""
      comparison      = "COMPARISON_GT"
      threshold_value = 2
      duration        = "0s"

      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
        group_by_fields      = ["resource.label.service_name"]
      }
    }
  }

  notification_channels = [google_monitoring_notification_channel.email.id]
  documentation {
    content = "A LibreGlance Cloud Run service answers 5xx. Check the logs of the service named in the alert."
  }
}

resource "google_monitoring_alert_policy" "errors_in_logs" {
  display_name = "LibreGlance: errors in the logs"
  combiner     = "OR"

  conditions {
    display_name = "More than 5 error lines in 10 minutes"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.errors.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 5
      duration        = "0s"

      aggregations {
        alignment_period     = "600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  notification_channels = [google_monitoring_notification_channel.email.id]
  documentation {
    content = "Repeated errors, typically LibreLinkUp or APNs failing for many accounts at once. Search the logs for lines starting with ERROR."
  }
}

resource "google_monitoring_alert_policy" "no_tick" {
  display_name = "LibreGlance: polling stopped"
  combiner     = "OR"

  conditions {
    display_name = "No /tick for 5 minutes"
    condition_absent {
      filter   = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.ticks.name}\" AND resource.type=\"cloud_run_revision\""
      duration = "300s"

      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  notification_channels = [google_monitoring_notification_channel.email.id]
  documentation {
    content = "Nobody gets updates. Check the Cloud Scheduler job libreglance-poll and the libreglance-poll service."
  }
}

resource "google_monitoring_alert_policy" "llu_version" {
  display_name = "LibreGlance: LibreLinkUp demanded a newer version"
  combiner     = "OR"

  conditions {
    display_name = "The server raised its LibreLinkUp version header"
    condition_matched_log {
      filter = "resource.type=\"cloud_run_revision\" AND textPayload:\"LibreLinkUp version raised\""
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "3600s"
    }
  }

  notification_channels = [google_monitoring_notification_channel.email.id]
  documentation {
    content = "Abbott raised the minimum LibreLinkUp app version and the server adapted by itself. Update VERSION in server/libreglance/llu.py and libreLinkUpVersion in the app."
  }
}
