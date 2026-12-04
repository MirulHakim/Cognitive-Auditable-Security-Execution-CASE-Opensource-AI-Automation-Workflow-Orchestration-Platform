export class SimulatedNotificationPort {
    sent = [];
    async notify(request) {
        this.sent.push(request);
        console.log(`[notify:SIMULATED] instance=${request.instanceId} step=${request.step.id} to=${request.recipient}`);
    }
}
//# sourceMappingURL=notifier.js.map