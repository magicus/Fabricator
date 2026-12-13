import assert from 'node:assert/strict'
import test from 'node:test'
import { getDisplayStatus, getEffectiveStatus } from './getEffectiveStatus.js'

test('shows a sleeping server while its power state stays running', () => {
  const server = { status: 'running', runtime: { status: 'running', sleeping: true } }
  assert.equal(getDisplayStatus(server), 'sleeping')
  assert.equal(getEffectiveStatus(server), 'running')
})

test('distinguishes a proxy waiting for a JVM from an active JVM', () => {
  const server = { status: 'running', runtime: { status: 'running', blinkWaiting: true } }
  assert.equal(getDisplayStatus(server), 'waiting')
  assert.equal(getEffectiveStatus(server), 'running')
})

test('a pending stop takes precedence over Blink runtime state', () => {
  const server = { status: 'stopping', runtime: { status: 'running', sleeping: true } }
  assert.equal(getDisplayStatus(server), 'stopping')
})

test('shows an unexpected Minecraft exit while keeping Blink power controls active', () => {
  const server = {
    status: 'running',
    runtime: { status: 'running', blinkWaiting: true, blinkJvmExit: 'signal: 9 (SIGKILL)' }
  }
  assert.equal(getDisplayStatus(server), 'blinkExited')
  assert.equal(getEffectiveStatus(server), 'running')
})
