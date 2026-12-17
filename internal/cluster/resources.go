package cluster

func labels(id string) object {
	return object{"app": "delivery", "video_id": id}
}

func resource(version, kind, id string, spec object) object {
	return object{
		"apiVersion": version, "kind": kind,
		"metadata": object{"name": "delivery-" + id, "namespace": "archive", "labels": labels(id)},
		"spec":     spec,
	}
}

func service(id string) object {
	return resource("v1", "Service", id, object{
		"selector": labels(id),
		"ports":    []object{{"name": "http", "port": 8080, "targetPort": 8080}},
	})
}

func probe(path string, period int) object {
	return object{"httpGet": object{"path": path, "port": 8080}, "periodSeconds": period, "timeoutSeconds": 2, "failureThreshold": 3}
}

func (c *Client) deployment(id, mode string) object {
	replicas := 1
	if mode == "static" {
		replicas = 3
	}
	container := object{
		"name": "delivery", "image": c.image, "imagePullPolicy": "Never",
		"ports": []object{{"name": "http", "containerPort": 8080}},
		"env": []object{
			{"name": "VIDEO_ID", "value": id},
			{"name": "ORIGIN_DIR", "value": "/origin"},
			{"name": "CACHE_DIR", "value": "/cache"},
		},
		"resources": object{
			"requests": object{"cpu": "100m", "memory": "32Mi"},
			"limits":   object{"cpu": "1", "memory": "128Mi"},
		},
		"readinessProbe": probe("/readyz", 1),
		"livenessProbe":  probe("/healthz", 5),
		"volumeMounts": []object{
			{"name": "origin", "mountPath": "/origin", "readOnly": true},
			{"name": "cache", "mountPath": "/cache"},
		},
		"securityContext": object{
			"allowPrivilegeEscalation": false, "readOnlyRootFilesystem": true,
			"capabilities": object{"drop": []string{"ALL"}},
		},
	}
	pod := object{
		"automountServiceAccountToken":  false,
		"terminationGracePeriodSeconds": 30,
		"containers":                    []object{container},
		"volumes": []object{
			{"name": "origin", "persistentVolumeClaim": object{"claimName": "origin", "readOnly": true}},
			{"name": "cache", "emptyDir": object{}},
		},
	}
	return resource("apps/v1", "Deployment", id, object{
		"replicas": replicas,
		"selector": object{"matchLabels": labels(id)},
		"template": object{"metadata": object{"labels": labels(id)}, "spec": pod},
	})
}

func (c *Client) autoscaler(id string) object {
	name := "delivery-" + id
	metric := object{
		"describedObject": object{"apiVersion": "v1", "kind": "Service", "name": name},
		"metric":          object{"name": "archive_segment_rps"},
		"target":          object{"type": "AverageValue", "averageValue": c.rps},
	}
	return resource("autoscaling/v2", "HorizontalPodAutoscaler", id, object{
		"scaleTargetRef": object{"apiVersion": "apps/v1", "kind": "Deployment", "name": name},
		"minReplicas":    1, "maxReplicas": 3,
		"metrics":  []object{{"type": "Object", "object": metric}},
		"behavior": object{"scaleDown": object{"stabilizationWindowSeconds": c.window}},
	})
}
