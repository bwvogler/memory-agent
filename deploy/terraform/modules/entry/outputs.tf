output "hostname" {
  description = "The one address to give everyone."
  value       = local.hostname
}

output "households" {
  description = "The households it sends people to."
  value       = local.names
}
